# Starr ClaimLens — Approved Model Configuration

The approved deployment set is limited to the two Microsoft Foundry deployments configured by environment variables:

| Deployment | Approved use |
|---|---|
| `gpt-4.1-mini` | Visual extraction of flagged document pages and English/Hindi notices or explanations after deterministic adjudication |
| `text-embedding-3-small` | Semantic component of hybrid policy-clause retrieval |

No other model or external web-search tool is approved for claim data flows. In particular, do not route claim processing to `gpt-4.1-nano`, `grok-4.3`, or an unapproved/independent Form Recognizer or Document Intelligence resource.

## Configuration

Set the following in an ignored `.env` file or the deployment secret manager. The endpoint and API key are intentionally blank in `.env.example`.

```dotenv
AZURE_OPENAI_ENDPOINT=
AZURE_OPENAI_API_KEY=
AZURE_OPENAI_CHAT_DEPLOYMENT=gpt-4.1-mini
AZURE_OPENAI_EMBEDDING_DEPLOYMENT=text-embedding-3-small
```

The endpoint may be a Microsoft Foundry OpenAI v1 base URL or its `/responses`/`/embeddings` URL. Credentials and endpoint values must not be written into source code, logs, or prompt transcripts.

## Deterministic boundaries

- PyMuPDF extracts clean digital PDF text locally, retaining page and line provenance.
- Only pages identified as scanned, table-heavy, form-like, or low-text/low-quality may be rendered and sent to the configured `gpt-4.1-mini` vision deployment. The extractor boundary supports later backend substitution without changing downstream adjudication.
- Policy PDFs are chunked by section with page and raw-text metadata. The retriever combines TF-IDF and embedding cosine similarity; the retrieved citation metadata is not inferred from the embedding.
- `Decimal` financial calculations, policy rules, fraud/consistency checks, decisions, and reason codes remain deterministic Python. The language model can only draft notices and clause explanations from the completed adjudication payload; responses that mismatch decision fields or introduce unsupported numeric values are rejected.
- If Foundry is not configured, local deterministic operation remains available. Pages that cannot be read locally require officer review; missing evidence is never fabricated.

The architecture and integration details are maintained in [PROPOSAL_ARCHITECTURE.md](PROPOSAL_ARCHITECTURE.md).
