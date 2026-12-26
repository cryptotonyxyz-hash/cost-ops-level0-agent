# Deploy on a Fly Sprite: Tony's steps

Nothing here has been deployed, registered or submitted. These are your steps when you choose to enter. Safe submit target: Dec 31, 2026 WAT, because the Jan 1 midnight PST deadline wording is ambiguous.

## 1. Account and Sprite (about 30 minutes, stop rule applies)

1. Go to https://fly.io/hackmas/ and sign in or create a Fly.io account.
2. Create a Sprite for Hack-mas. Compute is on Fly's Free plan for the hackathon; do not add a paid plan or card charge to enter.
3. Look at the Sprites connectors available in your account. The rules require at least one Sprites connector. Pick the easiest official one that fits, for example a connector that can post a message or store a file, and note its exact name from your account. Do not guess connector names from outside.
4. Confirm your DeepSeek key (or Gemini key as fallback) works as your brought model subscription. If a paid subscription you do not have is required, stop and skip. The prizes do not justify buying one.

## 2. Put the code on the Sprite

Option A, GitHub: push this folder to a new public repo (ask Muse first, repo writes need your approval), then clone it inside the Sprite.

Option B, upload: copy the folder into the Sprite with whatever file transfer the Sprite UI offers.

Then inside the Sprite:

```bash
cd fly-hackmas-cost-ops-agent
python3 -m unittest discover -s tests -v
python3 agent.py --input examples/sample-input.json --no-research
```

All tests should pass and the sample teardown should print.

## 3. Connect DeepSeek through a Custom API connector (preferred)

In the Fly dashboard: Connectors, Add connection, Custom API. Base URL `https://api.deepseek.com`, token = your DeepSeek key entered only in that form, auth header `Authorization` with `Bearer` prefix. Grant access to this Sprite by name prefix or label (deny-by-default until you do). The key stays in the connector; the agent discovers the gateway inside the Sprite via `sprite-env connectors find deepseek --json` and calls it with no Authorization header.

Verify inside the Sprite, then check the agent sees it:

```bash
sprite-env connectors find deepseek --json   # want match: connected
python3 agent.py --provider-status
```

Gemini fallback only: set `GEMINI_API_KEY` in the Sprite environment or secret store. Never paste any key into code, the README, a screenshot, chat, or the demo video. With no connector and no key the agent still runs and writes a deterministic evidence-cited narrative.

## 4. Run the web demo

```bash
python3 agent.py --serve --host 0.0.0.0 --port 8080
```

Open the Sprite's public URL for port 8080 if the Sprite exposes one. Run Sample 1 (research by name only: Gemini grounded search, estimated driver ranges, scenario dashboard), Sample 2 (portfolio refusal: no cost model, qualification questions) and Sample 3 (fictional logistics: full estimate model offline), and confirm they render with the cited narrative. Check the premium UI on mobile width before recording. Keep it running for the demo recording.

## 5. Wire one Sprites connector

The DeepSeek Custom API connector from step 3 is the Hack-mas connector: the research and narrative paths call it through the Sprites gateway: grounded search by business name first, cited narrative after. The agent also accepts connector-shaped input at `POST /connector/event` with `{"payload": {...same fields as examples/sample-input.json...}}` and returns the teardown JSON. Keep the human approval gate: nothing messages any real business.

Record in the submission exactly which connector you used, as named in your Fly account.

## 6. Demo and submit (by Dec 31 WAT)

1. Record the 60-second demo from SUBMISSION.md using fictional data only.
2. Post the demo on X, Bluesky, LinkedIn or Reddit and tag @flydotio, after approving the exact post text.
3. Submit code link, demo link and the short description from SUBMISSION.md before the deadline.
4. One entry per developer. Built during the Hack-mas window.

## Kill rules

- Sprite or connector setup eats more than about 30 minutes plus one retry: park it. Protect Dec 28 follow-ups, Dec 31 deadlines and Jan 3 Evergreen.
- Any step asking for payment, a card charge or a paid model subscription: stop.
- Never demo with a real brand's name and invented numbers presented as theirs. Fictional sample, or a real brand only with figures clearly labelled as an outside-in model.
