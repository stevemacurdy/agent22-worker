"""
Agent #22 Worker — Quote Extraction Service

Uses Claude to analyze transcripts and find the best quotes.
"""

import json
import structlog
from tenacity import retry, stop_after_attempt, wait_exponential, retry_if_exception_type
import anthropic

from config import config

logger = structlog.get_logger(__name__)

# Claude Sonnet pricing (approx)
CLAUDE_INPUT_COST_PER_1K = 0.003
CLAUDE_OUTPUT_COST_PER_1K = 0.015


def format_time(seconds: float) -> str:
    mins = int(seconds // 60)
    secs = int(seconds % 60)
    return f"{mins:02d}:{secs:02d}"


class QuoteExtractorService:
    def __init__(self):
        self.client = anthropic.Anthropic(api_key=config.ANTHROPIC_API_KEY)

    @retry(
        stop=stop_after_attempt(2),
        wait=wait_exponential(multiplier=2, min=2, max=15),
        retry=retry_if_exception_type((anthropic.APITimeoutError, anthropic.APIConnectionError)),
    )
    def extract_quotes(
        self,
        segments: list[dict],
        criteria: str,
        max_quotes: int = 10,
        context: str | None = None,
    ) -> dict:
        """
        Analyze transcript and extract best quotes.

        Returns:
            {
                "quotes": [{
                    "text", "speaker_name", "start_time_sec", "end_time_sec",
                    "start_formatted", "end_formatted",
                    "score", "category", "reason"
                }],
                "cost_usd": float
            }
        """
        # Build timestamped transcript
        transcript_lines = []
        for s in segments:
            transcript_lines.append(
                f"[{format_time(s['start'])} - {format_time(s['end'])}] {s.get('speaker', 'Speaker')}: {s['text']}"
            )
        transcript_text = "\n".join(transcript_lines)

        context_block = f"\n<context>\n{context}\n</context>\n" if context else ""

        prompt = f"""You are a professional video editor's assistant. Analyze this interview transcript and extract the {max_quotes} best quotes.

<criteria>
{criteria}
</criteria>
{context_block}
<transcript>
{transcript_text}
</transcript>

For each quote:
1. Extract the exact text as spoken (clean up minor stutters/filler words, keep it authentic)
2. Use the exact start and end timestamps from the transcript segments
3. Assign a relevance/impact score from 1-10
4. Categorize: "results", "satisfaction", "endorsement", "transformation", "pain_point", "process", "relationship"
5. Explain briefly why this quote is powerful

IMPORTANT:
- Select complete thoughts — never cut mid-sentence
- Prefer quotes that stand alone without context
- Prioritize emotional impact and specificity over generic praise
- If a quote spans multiple segments, use the first segment's start and last segment's end

Respond with ONLY valid JSON:
{{
  "quotes": [
    {{
      "text": "exact quote text",
      "speaker_name": "Speaker name if identifiable, else null",
      "start_time_sec": 45.2,
      "end_time_sec": 58.7,
      "score": 9,
      "category": "results",
      "reason": "Specific measurable outcome"
    }}
  ]
}}"""

        response = self.client.messages.create(
            model="claude-sonnet-4-20250514",
            max_tokens=4096,
            messages=[{"role": "user", "content": prompt}],
        )

        # Parse response
        text = response.content[0].text.strip()
        if text.startswith("```"):
            text = text.split("\n", 1)[1].rsplit("```", 1)[0]

        data = json.loads(text)

        # Calculate cost
        input_tokens = response.usage.input_tokens
        output_tokens = response.usage.output_tokens
        cost = (input_tokens / 1000 * CLAUDE_INPUT_COST_PER_1K) + \
               (output_tokens / 1000 * CLAUDE_OUTPUT_COST_PER_1K)

        # Enrich quotes
        quotes = []
        for i, q in enumerate(data.get("quotes", [])):
            start = q["start_time_sec"]
            end = q["end_time_sec"]

            # Validate duration bounds
            duration = end - start
            if duration < config.MIN_CLIP_DURATION_SEC:
                logger.warning("quote.too_short", quote_idx=i, duration=duration)
                continue
            if duration > config.MAX_CLIP_DURATION_SEC:
                logger.warning("quote.too_long", quote_idx=i, duration=duration)
                end = start + config.MAX_CLIP_DURATION_SEC

            quotes.append({
                "text": q["text"],
                "speaker_name": q.get("speaker_name"),
                "start_time_sec": start,
                "end_time_sec": end,
                "start_formatted": format_time(start),
                "end_formatted": format_time(end),
                "score": q.get("score", 5),
                "category": q.get("category", "general"),
                "reason": q.get("reason", ""),
                "rank_in_file": i,
            })

        # Sort by score
        quotes.sort(key=lambda q: q["score"], reverse=True)

        logger.info("extraction.complete", quotes=len(quotes), cost_usd=round(cost, 4))

        return {
            "quotes": quotes,
            "cost_usd": round(cost, 4),
        }
