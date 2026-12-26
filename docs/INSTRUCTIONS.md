Prompt: fix the gaps in 1b36b33 and simplify the OCR stack

Paste everything below the line into your coding agent, started at the root of Starr_ClaimLens main (1b36b33 or later). This builds on CLAIMLENS_AGENT_GRANULARITY_FIX_PROMPT.md. Its constraints still apply, and LLM client construction, auth and models remain out of scope.

Verified problems (reproduce each one in a test before fixing it)

The chat is broken. The route workbench_claim_chat still builds the old dict and calls ClaimChatbotAgent().answer(body.question, context). The new signature is answer(ctx: ClaimContext, question, ...), so every chat request raises TypeError: expected string or bytes-like object, got 'dict'.

The LLM path is gone. chatbot.py now always returns mode="deterministic" with fallback_reason="llm_unavailable", even when a client is configured. Before this commit, configured deployments answered through the LLM.

The composer is generic, not per intent. Results on loaded claims:

"How much did co-pay take?" (CLM009) has no co-pay amount or % in the text.

"Why was room rent reduced?" (CLM005) has no rate vs limit, % paid or linked lines.

"List the bill lines" (CLM004) lists no lines; there is no line / "bill" intent.

The waterfall breakdown is added only for decision/explain_all.

evidence[].fact_id and policy[].fact_id are empty, and fact_ids is just the first 10 facts.

Grounding gaps.

The claim's own id is never a fact, so every answer reports unsupported: ['CLM004']. An LLM answer would therefore always fail validation.

Bare numbers without ₹/INR (e.g. 4500, 10 days) are not checked, so invented amounts written without a currency sign pass.

Version A has no policy rule rows. narrative_view(...).policy_rows reads policy.rows, which only Version B's narrative produces. Build the rule rows from calculation_steps + policy.citations + policy_context when they are absent.

pack() doesn't use the intents. It checks key in intents, but intents are named room/copay/..., never lines/rules. Add the intent -> section map, and drop whole items (not whole sections) when over budget.

ClaimChatRequest still lacks history and language. The UI still shows data.answer + modeTag, ignores sections/follow_ups, and tests data.mode === 'foundry'.

Not started:

the orchestrator (still the legacy engine);

llm_handoff / AdjudicationPayload. The two false notice rejections are still there: "Partial approval of ₹35,700." and "Partially approved: ₹35,700.00 is payable.".

tests for context, chatbot, the orchestrator and the notice validator.

OCR (copilot/ocr.py).

Without PyMuPDF installed, every claim PDF returns engine="unavailable" with no text. _render_pdf_with_pypdfium2 is defined but never called. Verified: claims/CLM001/scan_01.pdf -> unavailable, 0 pages, while images OCR fine.

When a vision extractor is configured, PDF pages with no text layer go to vision before RapidOCR. All 144 claim PDF pages have no text layer, so every page would be sent to the LLM, and RapidOCR never runs on PDFs.

The weak-page rule is applied to images but not to RapidOCR results on PDFs.

The engine string always starts with pymupdf, even when another renderer is used.

tests/test_multi_agent.py::test_policy_pdf_is_extracted_and_chunked_locally fails with ModuleNotFoundError: pymupdf.

Fixes

A. Chat route and agent

In the route, use build_claim_context(claim_id, audience="officer", language=...) and agent.answer(ctx, question, history=..., language=...). Delete the old dict and the 600-character "excerpt".

Add history (≤ 6 turns, ≤ 2000 characters each) and language (auto|en|hi) to ClaimChatRequest, with extra="forbid".

Restore the LLM path exactly as specified in section 5.4 of the granularity prompt: the existing client resolution, structured output, the validation chain, and a specific fallback_reason.

Add claim_id (and, for officers, the policy number) as facts.

B. Composers

Write one composer per intent, with the specifics listed in section 5.3 of the granularity prompt.

Add a line intent ("bill", "line", "item", "charge", and fuzzy matching on descriptions) that lists every line with billed, payable and reason.

Fill in real fact_ids. Derive citations from the cited facts.

C. Grounding

Add bare-number checking: any number of 3 or more digits, or any decimal, must be in the allowed set. Small counts are allowed only if they match a count fact.

Add dates without a year when the day and month match a fact.

Tests: an invented 4500 fails, and the claim's own id passes.

D. Version A rule rows

Build rules from calculation_steps, citations and policy_context:

room (rate vs limit, % paid), non-payables (named items), sub-limit (cap vs claimed), co-pay (% and base);

each waiting period (passed / pending / n/a).

E. UI

Render the sections, clickable refs, follow-up chips, an EN/HI toggle, and history in sessionStorage.

The mode chip shows provider · model when the LLM answered, and "Offline grounded" plus a tooltip with fallback_reason otherwise. No innerHTML.

F. Remaining parts of the granularity prompt

The orchestrator on the shared evaluator, the notice payload facts and validator fixes, and all the listed tests and golden answers.

G. OCR stack: drop PyMuPDF and keep RapidOCR

Render and read PDFs with pypdfium2 only. It is already a dependency, Apache-2.0/BSD-3 licensed, and installs from the internal mirror. It is built on PDFium, the PDF engine used in Chrome.

Text layer: page.get_textpage().get_text_range().

Render: page.render(scale=dpi/72).to_pil().

Page pipeline (one function for PDFs and images):

Text layer, if present and passes _needs_tier2; this is for future digital e-bills.

RapidOCR on the rendered page.

Vision fallback only for pages that fail _is_weak_page, and only if an extractor is already configured.

Engine string: built from what was actually used, e.g. pdfium+rapidocr, pdfium-text, pdfium+rapidocr+llm-vision.

Replace pymupdf in copilot/agents/policy_rag.py and scripts/build_policy_clauses.py with pypdfium2 text extraction. The 3 policy PDF pages have text layers.

Dependencies: remove pymupdf from pyproject.toml. Update tests/test_multi_agent.py to build its test PDF without PyMuPDF (e.g. ship a tiny fixture PDF, or generate one with pypdfium2's PdfDocument.new()), so it runs everywhere.

Tests:

a scanned claim PDF yields text through pdfium+rapidocr with line_provenance, in an environment without PyMuPDF;

with a fake vision extractor configured, it is called only for weak pages;

policy clauses rebuild byte-identically (compare clauses.json before and after).

Acceptance

The chat route returns 200 with sectioned, granular answers for the golden questions in section 9 of the granularity prompt. Zero unsupported tokens, the claim id included.

With a client configured, mode=llm answers validate. Without one, fallback_reason="llm_unavailable".

Every claim PDF is OCR'd locally with no PyMuPDF installed. RapidOCR runs before any vision call. pymupdf is no longer in the dependencies.

pytest -q is fully green (no PyMuPDF failure), with the new tests added.