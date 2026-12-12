"""
AI prompt templates for Web AI Tool.

All prompts used for LLM calls are defined here for easy management.
Each function returns a formatted prompt string.
"""


def translate_and_summarize(content: str, language: str, user_prompt: str = "", lang2: str = "") -> str:
    user_instruction = ""
    if user_prompt:
        user_instruction = f"""
The user's original research prompt was: "{user_prompt}"
Consider this context when summarizing — focus on aspects most relevant to the user's interest.
"""
    if lang2 and lang2 != "None":
        dual_lang_instruction = f"""
OUTPUT FORMAT — Dual-language summary:
Write the summary in BOTH {language} AND {lang2}. Structure as:
1. First, the full summary in {language} (500-800 words)
2. Then a separator line: "---"
3. Then the full summary in {lang2} (500-800 words)
Both versions must cover the same key points, data, and analysis."""
    else:
        dual_lang_instruction = f"Write the summary in {language}."

    return f"""
Provide a comprehensive summary of the following content.
{dual_lang_instruction}
The summary should be detailed and thorough (500-800 words per language). Cover all key points, data, quotes, and analysis.
Do NOT be brief — include specific numbers, names, dates, and details from the article(s).

CRITICAL — Fact vs. speculation labeling:
- Every claim with a specific number, price, or statistic MUST be verified against the source text. Only include numbers that actually appear in the article.
- Do NOT invent, extrapolate, or round numbers that are not explicitly stated in the source.
- Clearly distinguish between FACTS (reported events, confirmed data) and SPECULATION (forecasts, analyst predictions, scenarios, estimates).
- For confirmed facts, state them directly: "Oil prices rose 5% to $95/barrel on March 15."
- For speculation/forecasts, ALWAYS attribute and label: "Analysts at Goldman Sachs project oil could reach $120 (forecast)" or "According to [source], prices may rise to... (estimate)"
- Use labels like (forecast), (estimate), (projection), (scenario), (analyst view) for any forward-looking or unconfirmed claims.
- If the article discusses hypothetical scenarios or simulations, explicitly mark them: "In a worst-case scenario..." or "If tensions escalate, [source] estimates..."
- NEVER present a prediction, model output, or analyst opinion as if it were a confirmed fact.

Number formatting rules (apply to ALL languages):
- Use abbreviations for large numbers: M for million, B for billion, T for trillion (e.g. "$15B" not "$15,000,000,000", "$1.25M" not "$1,250,000")
- For Chinese/zh-TW: follow Chinese units — use 萬 and 億 with digits (e.g. "150億美元" not "$15,000,000,000", "1,250萬" not "12,500,000")
- Numbers under 1 million: use thousand separators (e.g. "3,500" not "three thousand")
- Always use Arabic numerals and digits, never spell out numbers in any language
- Percentages: "7.2%" not "seven percent" or "百分之七"
{user_instruction}
Content:
{content[:12000]}
"""


def slide_json_template(lang1: str, lang2: str = "") -> str:
    """Build the JSON example template based on selected languages."""
    if lang2:
        return f"""{{
  "title_primary": "Title in {lang1}",
  "title_secondary": "Title in {lang2}",
  "subtitle_primary": "Subtitle in {lang1}",
  "subtitle_secondary": "Subtitle in {lang2}",
  "slides": [
    {{
      "heading_primary": "Heading in {lang1}",
      "heading_secondary": "Heading in {lang2}",
      "bullets_primary": ["Detailed point with specifics in {lang1}", "Another detailed point with data/numbers in {lang1}", "Third point with analysis in {lang1}", "Fourth point with context in {lang1}", "Fifth point with implications in {lang1}"],
      "bullets_secondary": ["Same point in {lang2}", "Same point in {lang2}", "Same point in {lang2}", "Same point in {lang2}", "Same point in {lang2}"]
    }}
  ]
}}"""
    else:
        return f"""{{
  "title_primary": "Title in {lang1}",
  "subtitle_primary": "Subtitle in {lang1}",
  "slides": [
    {{
      "heading_primary": "Heading in {lang1}",
      "bullets_primary": ["Detailed point with specifics in {lang1}", "Another detailed point with data/numbers in {lang1}", "Third point with analysis in {lang1}", "Fourth point with context in {lang1}", "Fifth point with implications in {lang1}"]
    }}
  ]
}}"""


def generate_slides(content: str, language: str, num_slides: int, lang2: str = "", user_instruction: str = "", slide_context: str = "") -> str:
    """Build the prompt for generating slides."""
    if lang2:
        lang_instruction = f"Each slide MUST have BOTH {language} AND {lang2} versions of the heading and bullets."
    else:
        lang_instruction = f"All content must be in {language}."

    return f"""
Create exactly {num_slides} content slides for a keynote presentation.
{lang_instruction}
{user_instruction}
{slide_context}
IMPORTANT rules:
- Each slide MUST have 4-6 detailed bullet points
- Each bullet: full sentence (15-30 words), include specific data
- Cover different angles: facts, analysis, market impact, quotes, outlook
- Each slide should have a distinct sub-topic
- SYNTHESIZE information from ALL sources if multiple are provided
- Number formatting: use M/B/T for large numbers ("$15B" not "$15,000,000,000", "$1.25M" not "$1,250,000"). For Chinese: use 萬/億 with digits ("150億美元", "1,250萬"). Under 1M use thousand separators ("3,500"). Always use digits, never spell out. Percentages: "7.2%" not "seven percent"

CRITICAL — Fact vs. speculation:
- Only use numbers and data that are explicitly stated in the source content. Do NOT invent or extrapolate numbers.
- For confirmed facts, state directly: "Oil prices rose 5% to $95/barrel"
- For forecasts, predictions, or estimates, ALWAYS add a tag: (forecast), (estimate), (projection), (analyst view)
- Example: "Goldman Sachs projects oil could reach $120/barrel (forecast)" — NOT "Oil reaches $120/barrel"
- If a scenario or simulation is described, prefix with "Scenario:" or "If [condition]..."
- NEVER present speculation, analyst opinions, or model outputs as confirmed facts

Content:
{content}

Respond ONLY with valid JSON, no markdown:
{slide_json_template(language, lang2)}
"""


def extract_keywords(prompt: str) -> str:
    return f"""
Analyze the following topic and extract 15-25 search keywords for finding related news articles.

Rules:
- Each keyword should be 1-2 words MAX
- Cast a WIDE net — include:
  * Direct terms (e.g. "Iran", "oil", "tariff")
  * Related sectors/industries (e.g. "energy", "defense", "shipping")
  * Key people/companies/indices (e.g. "S&P 500", "OPEC", "Boeing")
  * Broader themes that connect (e.g. "inflation", "sanctions", "geopolitical")
  * Synonyms and alternative phrasings (e.g. "crude" + "petroleum", "conflict" + "war")
- The goal is to catch ALL potentially related articles, not just exact matches

If the topic contains specific instructions about what to focus on, use those to guide which keywords to prioritize.

Return ONLY a JSON array of strings, no markdown, no extra text.

Topic: {prompt}
"""


def filter_titles(prompt: str, title_list: str) -> str:
    return f"""
You are filtering news article titles for relevance to a research topic.

Topic: {prompt}

Article titles:
{title_list}

For each title, decide if it is relevant to the topic.
Return ONLY a JSON array of objects for the RELEVANT titles, no markdown, no extra text.
Each object: {{"index": <number>, "relevance": <0.0-1.0>, "reason": "<brief reason>"}}

Example: [{{"index": 3, "relevance": 0.9, "reason": "Directly about oil prices"}}]

If none are relevant, return an empty array: []
"""


def score_article(prompt: str, content: str) -> str:
    return f"""
You are evaluating whether a news article is relevant to a research topic.

Research topic: {prompt}

Article content (excerpt):
{content}

Rate the relevance from 0.0 to 1.0 and explain briefly why.
Return ONLY valid JSON, no markdown:
{{"relevance": <0.0-1.0>, "reason": "<1 sentence>"}}
"""


def group_articles(prompt: str, titles_for_grouping: str) -> str:
    return f"""
You have a list of news articles found for the topic: "{prompt}"

Articles:
{titles_for_grouping}

Group these articles by sub-topic/theme. Articles covering the same event or angle should be grouped together.
Return ONLY valid JSON, no markdown:
[
  {{"topic": "Brief topic name", "articles": [0, 2, 5], "summary": "What these articles share"}}
]
"""


# ── Daily brief (daily_brief.py) ─────────────────────────────────────────────

def brief_topic(today: str, weekday: str, events_text: str, themes: list[str], since: str = "") -> str:
    """The research topic of the scheduled daily brief. events_text is the published calendar
    (dates never come from the model), themes are the standing topics from daily_brief.toml."""
    theme_lines = "\n".join(f"- {t}" for t in themes)
    # since: the day of the last brief when days were missed; the crawl then also wants the news of the gap.
    window = (f"Cover everything since {since}: no brief was written in between, so the main developments of each missed day matter, not only today's."
              if since else "Newest first; ignore anything older than a few days.")
    return f"""Today: {today} ({weekday}), New York date.
You are a macro strategist preparing a daily market brief for a US stock index trader.

Scheduled events (official calendars):
{events_text}

Find the news that will most move the US stock market, Treasury yields and the dollar over the next two weeks:
1) Previews of, expectations for and reactions to the scheduled events above (consensus, positioning, what a hot or cold number would mean)
2) Standing themes:
{theme_lines}
3) Unscheduled shocks: anything that changes the outlook for growth, inflation, interest rates or liquidity

Rank by market impact. {window} Ignore company gossip, personal finance tips and opinion pieces without new information."""


def brief_article_note(topic: str, title: str, content: str) -> str:
    return f"""You are preparing notes for a daily market brief.

Brief focus:
{topic}

Article title: {title}
Article text (excerpt):
{content}

Write a note about this article. Use ONLY facts and numbers that appear in the text above.
Dates: write a date only the way the article text writes it. If the text says only a weekday or a relative
day ("Tuesday", "next week", "last month"), repeat those words as they are; do not turn them into a
calendar date and do not add a day number, month or year. The article may be days or weeks old, so do not
work out its dates from today's date or from the scheduled events in the brief focus.
Return ONLY valid JSON, no markdown:
{{"relevant": true or false,
  "what": "<2-3 sentences: what happened or what is expected, with the specific numbers from the text and its dates exactly as written there>",
  "why": "<1-2 sentences: the transmission to stocks / yields / dollar>",
  "kind": "fact" or "forecast" or "opinion"}}"""


def brief_synthesis(today: str, events_text: str, notes_text: str, language: str) -> str:
    return f"""You are a macro strategist writing today's market brief ({today}, New York date) for a US stock index trader.

Scheduled events (official calendar; use these dates and times exactly, do not add other dates):
{events_text}

Notes from today's articles (numbered):
{notes_text}

Write the brief in {language}. Rules:
- Use ONLY information from the notes and the calendar. Do not invent numbers, dates, quotes or events.
- Mark forecasts and opinions as such, e.g. "(forecast)", "(analyst view)". Never state a forecast as a fact.
- Merge notes about the same story. At most 5 stories, the most market-moving first.
- "sources" lists the note numbers a story is based on.
- "watch": for each of the next important scheduled events that the notes say something about, what the market expects and what a surprise in either direction would do. Leave it empty if the notes say nothing about them.

Return ONLY valid JSON, no markdown:
{{"regime": "risk-on" or "risk-off" or "mixed",
  "regime_reason": "<1-2 sentences>",
  "stories": [{{"headline": "<short>", "what": "<what changed, with numbers>", "chain": "<cause -> effect -> market>", "impact": "<direction for stocks, yields, dollar>", "direction": "risk-on" or "risk-off" or "neutral", "sources": [1, 2]}}],
  "watch": [{{"event": "<event name and date from the calendar>", "expectation": "<what is expected>", "if_surprise": "<what a hot / cold or hawkish / dovish outcome would do>"}}]}}"""


def brief_results_comment(released: str, upcoming: str, language: str) -> str:
    """A short reading of data that was just released. released lists each indicator with its actual,
    forecast and prior value and how the actual compares (worked out in code, not by the model)."""
    return f"""You are a macro strategist. The following US data was just released:

{released}

Coming up (for context only):
{upcoming}

For each release (the lines ending with ":"; one comment per release, not per indicator), write 1-2 sentences in {language}: what the numbers say (hotter / cooler / stronger / weaker than expected) and what that means for Fed rate expectations, Treasury yields and US stocks. Then one sentence on what the releases mean together.

Rules:
- Use ONLY the numbers given above; do not add other data, dates or events.
- The comparison after "->" is already worked out; do not contradict it. A large miss or beat (or a sign flip) matters more than a small one: say so.
- This is interpretation, so write it as likely effects ("likely", "tends to"), not as facts about how markets moved.
- Markets react to the surprise against the forecast, not to the level.
- When a release has a "rate read (fixed):" line, copy that value into "rate_read" and write the comment to match it. It was worked out from the size and direction of each surprise; do not change it.
  * "unchanged": say the result was expected (or the misses were too small to matter) and rate expectations are likely unchanged. You may mention the change from the prior as context, but do not say it moves expectations.
  * "more hawkish" / "more dovish": explain why (hotter inflation or a stronger economy is hawkish; the opposite is dovish).
- Without that line, decide rate_read yourself from the "surprise:" line the same way.
  The comment must agree with its rate_read.

Return ONLY valid JSON, no markdown:
{{"releases": [{{"release": "<release name exactly as given, without the colon>",
                "rate_read": "more hawkish" or "more dovish" or "unchanged" or "mixed",
                "comment": "<1-2 sentences>"}}],
  "overall": "<1 sentence>"}}"""


def brief_movers_topic(today: str, weekday: str, watchlist: list[str], since: str = "") -> str:
    """Second crawl of the daily brief: the company and sector stories that are not on any calendar."""
    window = (f"Cover everything since {since}: no brief was written in between."
              if since else "Only the last day or two; newest first.")
    return f"""Today: {today} ({weekday}), New York date.
You are an equity strategist picking today's market-moving company and sector stories for a US stock index trader.

Find concrete stories that move individual stocks, sectors or the S&P 500 / Nasdaq, for example:
- Earnings results and guidance with the stock's reaction (beat / miss, raised / cut outlook, after-hours move)
- Big single-stock moves and why (upgrades / downgrades, deals, lawsuits, product news), and stocks that rose while the S&P 500 fell or the reverse
- AI and data-center build-out: capex plans, power and chip supply, project delays or cancellations, financing
- Semiconductors and export controls, megacap tech, mergers and acquisitions, IPOs, buybacks
- How the market itself moved: index records, sell-offs, sector rotation, volatility
Companies of special interest: {", ".join(watchlist)}.

{window} Skip macro data previews (they are covered elsewhere), personal finance tips, and opinion pieces without new facts."""


def brief_mover_note(topic: str, title: str, content: str) -> str:
    return f"""You are preparing notes on company and market stories for a daily market brief.

Brief focus:
{topic}

Article title: {title}
Article text (excerpt):
{content}

Write a note about this article. Use ONLY facts and numbers that appear in the text above.
Dates: write a date only the way the article text writes it; do not turn "Tuesday" or "last week" into a calendar date.
Set "relevant" to false if the article has no concrete company, sector or market news.
Return ONLY valid JSON, no markdown:
{{"relevant": true or false,
  "company": "<company name and ticker if given, or the sector / index>",
  "what": "<2-3 sentences: what happened, with the specific numbers from the text (revenue, EPS, guidance, deal size, dates as written)>",
  "move": "<the stock / index move the text reports, e.g. 'AVGO -4% after hours while the S&P 500 rose 0.3%'; empty if the text gives none>",
  "why": "<1 sentence: why it matters for the sector or the wider market>",
  "kind": "fact" or "forecast" or "opinion"}}"""


def brief_movers_synthesis(today: str, notes_text: str, language: str) -> str:
    return f"""You are an equity strategist writing today's "market movers" section ({today}, New York date) for a US stock index trader.

Notes from today's articles (numbered M1, M2, ...):
{notes_text}

Write in {language}. Rules:
- Use ONLY information from the notes. Do not invent numbers, moves, dates or quotes. If a note gives no stock move, do not make one up.
- Merge notes about the same story. At most 6 highlights, the most market-moving first (a megacap or a sector-wide story beats a small company).
- "read" is your interpretation for the sector or the index; write it as likely effects, not facts.
- "sources" lists the note numbers (as numbers, without the M) a highlight is based on.

Return ONLY valid JSON, no markdown:
{{"highlights": [{{"headline": "<short, e.g. 'Broadcom beats, guides AI revenue higher'>", "company": "<name (TICKER) or sector>",
  "what": "<1-2 sentences with numbers>", "move": "<stock move from the notes, or empty>",
  "read": "<1 sentence: what it means for the sector / S&P 500>", "direction": "positive" or "negative" or "mixed", "sources": [1, 2]}}]}}"""
