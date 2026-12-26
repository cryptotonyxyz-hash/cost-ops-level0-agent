# Cost Ops Level 0 Agent

A personal operations agent built for Fly.io Hack-mas (Dec 26, 2026 to Jan 1, 2027).

**Give it only a business name.** Website and notes are optional, and nobody has to know the business's volume, minutes or wages. The agent researches independently: Google Gemini, reached through a connected Sprites connector so the key never enters the Sprite, searches with Google Search grounding when supported (otherwise its knowledge is labelled UNVERIFIED), finds the official website, and the agent reads the homepage plus public detail pages such as about, services, pricing, contact and FAQ. It classifies the business first. A personal portfolio, a blog, an unidentified name, or thin evidence gets qualification questions and no cost model. For an operational business it separates sourced evidence from inference, names competitors with a label on each (evidenced in public text, grounded research, or likely competitor from model knowledge, UNVERIFIED), estimates every cost driver (volume, manual minutes, target minutes, wage, failure rate, cost per failure) as a low/base/high range with basis and rationale, and runs deterministic maths on all three scenarios with a 50 percent haircut. Manual inputs still exist, collapsed in the UI as optional overrides for anyone who knows a real figure.

This is the Level 0 method an operations specialist uses before asking a business for internal data: research from outside, model what the workflow may cost, show the uncertainty honestly, then qualify the numbers with the team.

## Why it is honest by design

- Research identity, workflow type and unit are the single source of truth (logistics, recruitment, salon, ecommerce, food, media, fintech, health, education, generic). Keyword site classification is only a fallback/conflict check: on conflict the agent trusts identified research and never blends drivers or unit from another type, so a digital media publisher gets cost per article/ad campaign with editorial/ad-ops drivers, never salon cost per booking.
- Estimates are ranges, not fake precision. Every driver shows low/base/high, its basis (grounded research, public scale signal, workflow benchmark, or manual override) and its rationale.
- Low/base/high are stress scenarios: all drivers move together, so the saving range is wide on purpose.
- A 50 percent haircut is applied to gross saving in every scenario before any headline number.
- Gemini research without grounded sources is labelled UNVERIFIED everywhere it matters. Competitors are matched on similar scale, same areas served and same customer/job, with the basis stating the scale and area match; global giants and tiny local players are excluded unless directly competing for the same customers in the same areas. They are labelled likely/UNVERIFIED when they come from model knowledge; they are market context only and never feed the cost maths or savings.
- A portfolio or unidentified business is refused. The agent estimates drivers only after evidencing an operational business; it does not invent a business to cost.
- Outside-in triangulation, each signal labelled fetched/grounded/UNVERIFIED: (1) public scale signals (locations, downloads, followers, stated volume), (2) pricing and take rate with a deterministic revenue sanity cap (modelled cost per unit vs revenue per unit, or basket x take rate; warns, never rewrites the maths), (3) headcount and hiring signals (employees, open support/ops roles, salary clues), (4) process observation from fetched pages (support channels, visible steps, refund policy, response-time clues), (6) competitor workflow compare (first competitor site fetched when research returns its URL; channels/steps/refund compared, otherwise labelled research-only), plus review mining (rating, review count, complaint themes as a failure signal). Estimate rationale cites the signal behind each driver.
- A volume sanity check warns (never rewrites the maths) when estimated volume dwarfs the workflow benchmark or the detected footprint (units per location/rider/employee), when a huge monthly saving is volume-driven, or when the low-to-high scenario spread makes the headline unstable. That is usually a geography error: global volume pitched as local. Metric cards and scenario bars show compact money (for example ₦22.1m, ₦302.25m) with the exact figure on hover and in the markdown report, so large figures never overflow their card.
- Qualification questions tell you exactly which estimates to verify first.
- Nothing is sent anywhere. No customer message, no email, no spend.
- Gemini researches and writes the evidence-cited narrative; deterministic code does all the maths. Narrative output that invents costs on a refusal, or skips evidence citations, is rejected and replaced with a deterministic cited summary. In the web UI the narrative markdown (headings, bullets, bold) is rendered with premium styling through an escape-first renderer, so no raw `###`/`**` shows and model output cannot inject HTML.

## Run it

No dependencies. Python 3.10 or newer.

Name only (researches by itself):

```bash
python3 agent.py --brand "Heyfood"
```

Name plus website, or with a known figure as an override:

```bash
python3 agent.py --brand "Example Logistics" --website https://example.com
python3 agent.py --brand "Example Logistics" --volume-per-day 350
```

Fictional sample (works without research):

```bash
python3 agent.py --input examples/sample-input.json --no-research
```

Add `--json` for machine-readable output, `--out report.md` to save, `--no-fetch` to skip website reading, `--no-research` to estimate from website/notes evidence plus workflow benchmarks only.

Web demo:

```bash
python3 agent.py --serve --host 0.0.0.0 --port 8080
```

The page is name-first, mobile-first, ink/cream/gold with Bricolage Grotesque, Instrument Sans and Space Mono. Sample 1 researches a business by name only. Sample 2 is a real personal portfolio and must refuse. Sample 3 is a clearly fictional logistics business. Cost inputs live in a collapsed overrides section. API routes: `GET /health`, `GET /api/provider-status`, `POST /api/teardown` with JSON such as `{"brand": "Heyfood"}` (add `"narrative": true` for the cited narrative, `"research": false` to skip Gemini research), and `POST /connector/event` accepting `{"payload": {...}}`.

## Gemini Sprites connector: research and narrative

Preferred route is Google Gemini through the connected Sprites connector, granted to this Sprite, so the key lives in the connector outside the Sprite and this code never sees, asks for, or stores it. Inside the Sprite it calls:

`POST $SPRITES_GEMINI_GATEWAY/v1beta/models/$GEMINI_MODEL:generateContent`

Research is knowledge-first to save grounding quota: one knowledge-only call (no `google_search` tool), labelled UNVERIFIED, and if it identifies the business no grounded call is spent. `google_search` grounding is tried only when knowledge cannot identify the business (or the knowledge call fails); a grounded answer with web sources is labelled grounded, without sources it stays UNVERIFIED. `SPRITES_GEMINI_GATEWAY` is configurable; its documented default for this Sprite is `http://sprite.internal/v1/gateway/gemini/Am57Fr8X0f48ZWLPYBy6Dg`. `GEMINI_MODEL` defaults to `gemini-3.5-flash-lite`. Connector requests send no credential header; the gateway attaches the connector credential. Set `COST_OPS_RESEARCH=off` to disable research.

Research routes, as available: direct Gemini API first when `GEMINI_API_KEY` is set in the environment or Fly secret store, then the Sprites connector gateway (inside the Sprite, where no direct key is set). In auto mode the connector route is skipped entirely when a direct key is configured and `sprite.internal` does not resolve in this environment (detected via Fly Machine env vars, else a cached DNS probe; `COST_OPS_SPRITE_INTERNAL=reachable|unreachable` overrides), so the public Machine never burns calls on a gaierror leg. Successful identified research and successful honest narrative are cached in memory for 6 hours per brand (`COST_OPS_CACHE_TTL_SECONDS`, 0 disables; failures and unidentified research are never cached), so a repeat demo run makes zero Gemini calls; cached research is named in the evidence gaps with its age. The narrative stays a second call on a cold cache because it must cite fetched evidence and quote the finished deterministic maths, which do not exist when research runs. Transient failures (HTTP 429, 5xx, timeout) retry up to 3 attempts with exponential backoff, honouring `Retry-After` capped at 5s (`COST_OPS_RETRY_BACKOFF_SECONDS` sets the base). If every route still fails, the report says **research unavailable, please retry** with safe diagnostics only (provider, grounded/knowledge, HTTP status and class, attempts; never a response body or credential), instead of mislabelling a quota/timeout failure as insufficient evidence. No domain is ever guessed to work around a failure; a supplied website is still fetched and classified, and can model on website/notes evidence plus benchmarks while research is down.

Other fallbacks remain: DeepSeek or another OpenAI-compatible API through a Sprites Custom API connector for narrative, then direct Gemini narrative with `GEMINI_API_KEY`. With no model route available the agent still estimates from website/notes evidence plus workflow benchmarks and writes a deterministic cited narrative, so the demo never depends on a key. Check the active route any time:

```bash
python3 agent.py --provider-status
python3 agent.py --brand "Heyfood" --narrative
```

See `.env.example`.

## Tests

```bash
python3 -m unittest discover -s tests -v
```

## Files

- `agent.py` the whole agent: research, estimation, cost model, workflow mapper, premium web demo, connector endpoint.
- `examples/sample-input.json` fictional logistics input, name and notes only.
- `examples/sample-output.md` generated sample teardown.
- `tests/test_agent.py` hand-checked maths and behaviour tests.
- `DEPLOY-FLY-SPRITE.md` how to run this on a Fly Sprite.
- `SUBMISSION.md` Hack-mas submission draft.
- `DEMO-SCRIPT.md` 60 second recording script.
- `LINKEDIN-POST.md` first person LinkedIn draft tagging @flydotio.

## Sample result

Fictional logistics brand, name and notes only. The agent estimates 50/200/600 orders per day, 6/8/12 manual minutes, 3/4/6 target minutes, ₦1,500/₦2,500/₦4,000 per staff hour, 4/8/15 percent failure rate and ₦800/₦1,500/₦3,000 per failure. Base current cost ₦453.33 per order, target ₦226.67, conservative saving after haircut ₦113.33 per order, about ₦589,333 per month at the base volume, with low/high stress scenarios either side. All figures are estimates until qualified with the business.
