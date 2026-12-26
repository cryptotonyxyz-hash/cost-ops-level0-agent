import json
import os
import sys
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import agent as _agent_module  # noqa: E402
from agent import (  # noqa: E402
    Inputs,
    build_cost_model,
    build_report,
    detect_workflow,
    gemini_narrative,
    inputs_from_mapping,
    render_markdown,
)


class CacheClearingTestCase(unittest.TestCase):
    def setUp(self):
        _agent_module._clear_caches()


class CostModelTests(CacheClearingTestCase):
    def test_hand_checked_maths(self):
        # 8 min at 2500/hour = 333.33; 8% x 1500 = 120; total 453.33
        # 4 min = 166.67; failures halved = 60; total 226.67
        # gross saving 226.67; 50% haircut -> 113.33 per unit
        m = build_cost_model(Inputs(brand="Sample"))
        self.assertAlmostEqual(m.current_handling_per_unit, 333.333, places=2)
        self.assertAlmostEqual(m.current_failure_per_unit, 120.0)
        self.assertAlmostEqual(m.current_total_per_unit, 453.333, places=2)
        self.assertAlmostEqual(m.optimized_total_per_unit, 226.667, places=2)
        self.assertAlmostEqual(m.conservative_saving_per_unit, 113.333, places=2)
        self.assertAlmostEqual(m.units_per_month, 9100)
        self.assertAlmostEqual(m.conservative_monthly_saving, 340 / 3 * 9100, delta=1)

    def test_break_even(self):
        m = build_cost_model(Inputs(brand="Sample", pilot_cost=350000))
        self.assertAlmostEqual(m.pilot_break_even_units, 350000 / 113.333, delta=1)
        self.assertGreater(m.pilot_break_even_days, 0)

    def test_no_saving_no_break_even(self):
        m = build_cost_model(Inputs(
            brand="Sample", manual_minutes_per_unit=4, target_minutes_per_unit=4,
            failure_rate=0,
        ))
        self.assertEqual(m.conservative_saving_per_unit, 0)
        self.assertIsNone(m.pilot_break_even_units)

    def test_invalid_inputs_rejected(self):
        with self.assertRaises(ValueError):
            build_cost_model(Inputs(brand=""))
        with self.assertRaises(ValueError):
            build_cost_model(Inputs(brand="X", failure_rate=1.5))
        with self.assertRaises(ValueError):
            build_cost_model(Inputs(
                brand="X", manual_minutes_per_unit=4, target_minutes_per_unit=8))


class ReportTests(CacheClearingTestCase):
    def test_logistics_detection_and_signals(self):
        report = build_report(Inputs(
            brand="Sample Logistics (fictional)",
            notes="Delivery by WhatsApp and phone, reviews mention delay and no rider, spreadsheet tracking.",
        ))
        self.assertEqual(report["workflow_type"], "logistics")
        self.assertTrue(report["evidence_signals"])
        md = render_markdown(report)
        for needle in ("Plain verdict", "Assumptions", "haircut",
                       "14-day pilot plan", "not company data",
                       "Qualification questions"):
            self.assertIn(needle, md)

    def test_recruitment_detection(self):
        name, _ = detect_workflow("recruitment agency, applicant screening, jobs portal")
        self.assertEqual(name, "recruitment")

    def test_generic_fallback(self):
        name, template = detect_workflow("a small local business")
        self.assertEqual(name, "generic operations")
        self.assertTrue(template["stages"])

    def test_inputs_from_mapping_coerces_numbers(self):
        inp = inputs_from_mapping({"brand": "X", "volume_per_day": "100",
                                   "unknown_field": "ignored"})
        self.assertEqual(inp.volume_per_day, 100.0)

    def test_gemini_without_key_returns_none(self):
        old = os.environ.pop("GEMINI_API_KEY", None)
        try:
            self.assertIsNone(gemini_narrative(build_report(Inputs(brand="X"))))
        finally:
            if old is not None:
                os.environ["GEMINI_API_KEY"] = old

    def test_report_is_json_serialisable(self):
        json.dumps(build_report(Inputs(brand="X")))



class NarrativeFormattingTests(CacheClearingTestCase):
    SAMPLE = (
        "### Evidence * Market Square operates retail stores [E1]. "
        "### Inference and Assumptions * **Inference:** order flow is "
        "manual. * **Assumptions:** drivers are ranges. "
        "### Where Money Leaks Money leaks during manual confirmation "
        "and uncoordinated dispatch. "
        "### What to Verify Before Quoting Savings * Verify volume. "
        "* Verify minutes.")

    def test_messy_inline_markdown_renders_clean(self):
        import agent
        out = agent.render_narrative_html(self.SAMPLE)
        self.assertNotIn("###", out)
        self.assertNotIn("**", out)
        self.assertIn("<h3 class='narrative-heading'>Evidence</h3>", out)
        self.assertIn("<strong>Inference:</strong>", out)
        self.assertIn("<li>Verify volume.</li>", out)
        self.assertIn("Money leaks during manual confirmation", out)
        self.assertIn("<span class='cite'>[E1]</span>", out)

    def test_narrative_html_is_escaped_before_markdown(self):
        import agent
        out = agent.render_narrative_html(
            "### Evidence\n- <script>alert(1)</script> **bold** "
            "<img src=x onerror=alert(2)>")
        self.assertNotIn("<script>", out)
        self.assertNotIn("<img", out)
        self.assertIn("&lt;script&gt;", out)
        self.assertIn("<strong>bold</strong>", out)

    def test_result_page_uses_formatted_narrative(self):
        import agent
        report = agent.process_request(
            {"brand": "Fictional Logistics Co (demo sample)",
             "notes": "Logistics delivery dispatch rider courier. "
                      "WhatsApp intake, delay, no rider, spreadsheet.",
             "unit": "order", **EXPLICIT, "volume_per_day": 350,
             "manual_minutes_per_unit": 8, "target_minutes_per_unit": 4},
            researcher=lambda *a: None)
        report["narrative"] = {"text": self.SAMPLE, "provider": "gemini"}
        page = agent.render_result_html(report)
        self.assertIn("narrative-card", page)
        self.assertIn("narrative-heading", page)
        # Raw markdown may remain only inside the full-report <pre>.
        narrative_section = page.split("Full markdown report")[0]
        self.assertNotIn("### Evidence", narrative_section)
        self.assertNotIn("**Inference:**", narrative_section)


if __name__ == "__main__":
    unittest.main()


PORTFOLIO_TEXT = (
    "Muiz Anthony Portfolio. About me: I am a operations specialist. "
    "My projects and selected work, my skills and my experience. "
    "Hire me. Download my resume. Get in touch with me."
)
EXPLICIT = {
    "volume_per_day": 5, "manual_minutes_per_unit": 15,
    "target_minutes_per_unit": 5, "wage_per_hour": 2500,
    "failure_rate": 0.08, "cost_per_failure": 1500,
}


class ClassificationGateTests(CacheClearingTestCase):
    def test_portfolio_refused_even_with_explicit_inputs(self):
        from agent import process_request
        seen = []
        def fake_fetch(url):
            seen.append(url)
            return PORTFOLIO_TEXT
        report = process_request(
            {"brand": "Muiz Anthony Portfolio",
             "website": "https://muizanthonyportfolio.vercel.app",
             "notes": "Portfolio website, enquiries by email and WhatsApp",
             "unit": "enquiry", **EXPLICIT}, fetcher=fake_fetch)
        self.assertEqual(seen, ["https://muizanthonyportfolio.vercel.app"])  # fetched by default
        self.assertEqual(report["status"], "needs_qualification")
        self.assertIsNone(report["cost_model"])
        self.assertEqual(report["site_classification"]["site_type"],
                         "personal portfolio")
        self.assertTrue(report["qualification_questions"])
        md = render_markdown(report)
        self.assertIn("No cost model", md)
        self.assertNotIn("₦745", md)

    def test_operational_site_without_manual_inputs_estimated(self):
        # Tony's redesign: user enters name/website only; agent estimates.
        from agent import process_request
        report = process_request(
            {"brand": "Example Logistics", "website": "https://example.com"},
            fetcher=lambda url: "Logistics delivery dispatch rider courier "
                                "book now, customers, opening hours",
            researcher=lambda *a: None)
        self.assertEqual(report["status"], "modelled")
        self.assertEqual(report["missing_inputs"], [])
        drivers = report["estimates"]["drivers"]
        for name in ("volume_per_day", "manual_minutes_per_unit",
                     "target_minutes_per_unit", "wage_per_hour",
                     "failure_rate", "cost_per_failure"):
            self.assertLessEqual(drivers[name]["low"], drivers[name]["base"])
            self.assertLessEqual(drivers[name]["base"], drivers[name]["high"])
            self.assertTrue(drivers[name]["rationale"])
            self.assertFalse(drivers[name]["verified"])
        scen = report["cost_model"]["scenarios"]
        self.assertLess(scen["low"]["conservative_monthly_saving"],
                        scen["base"]["conservative_monthly_saving"])
        self.assertLess(scen["base"]["conservative_monthly_saving"],
                        scen["high"]["conservative_monthly_saving"])

    def test_operational_site_with_explicit_inputs_costed(self):
        from agent import process_request
        report = process_request(
            {"brand": "Example Logistics", "website": "https://example.com",
             "unit": "order", **EXPLICIT,
             "volume_per_day": 350, "manual_minutes_per_unit": 8,
             "target_minutes_per_unit": 4},
            fetcher=lambda url: "Logistics delivery dispatch rider courier "
                                "book now, customers, opening hours",
            researcher=lambda *a: None)
        self.assertEqual(report["status"], "modelled")
        self.assertAlmostEqual(
            report["cost_model"]["current_total_per_unit"], 453.333, places=2)

    def test_fetch_failure_refused_not_invented(self):
        from agent import process_request
        def boom(url):
            raise ValueError("host does not resolve")
        report = process_request(
            {"brand": "X Logistics", "website": "https://nope.example",
             **EXPLICIT}, fetcher=boom, researcher=lambda *a: None)
        self.assertIsNone(report["cost_model"])
        self.assertIn("could not be read", report["refusal_reason"])

    def test_insufficient_evidence_refused(self):
        from agent import classify_site, process_request
        self.assertFalse(classify_site("Welcome to our website")["operational"])
        report = process_request(
            {"brand": "Mystery", "website": "https://example.com", **EXPLICIT},
            fetcher=lambda url: "Welcome. Home. Contact.",
            researcher=lambda *a: None)
        self.assertIsNone(report["cost_model"])

    def test_no_website_no_notes_refused_in_web_flow(self):
        from agent import process_request
        report = process_request({"brand": "Mystery", **EXPLICIT},
                                 researcher=lambda *a: None)
        self.assertIsNone(report["cost_model"])

    def test_form_has_no_invented_default_values(self):
        from agent import FORM_HTML
        self.assertNotIn('value="350"', FORM_HTML)
        self.assertNotIn('value="8"', FORM_HTML)
        self.assertNotIn("Sample Logistics", FORM_HTML)

    def test_private_url_fetch_refused(self):
        from agent import fetch_website_text
        with self.assertRaises(ValueError):
            fetch_website_text("http://127.0.0.1:8080/")


class Level0EvidenceTests(CacheClearingTestCase):
    def _pages(self):
        return {
            "https://example.com": {
                "url": "https://example.com", "title": "Example Logistics",
                "headings": ["Delivery across Lagos"], "meta_description": "",
                "text": "Logistics delivery dispatch rider courier. "
                        "Book a delivery on WhatsApp. Opening hours 8 to 6.",
                "links": [
                    {"url": "https://example.com/pricing", "label": "Pricing"},
                    {"url": "https://example.com/login", "label": "Login"},
                    {"url": "https://other.example/about", "label": "About"},
                    {"url": "https://example.com/contact", "label": "Contact"},
                ]},
            "https://example.com/pricing": {
                "url": "https://example.com/pricing", "title": "Pricing",
                "headings": [], "meta_description": "",
                "text": "Price list for delivery orders. Refund policy here.",
                "links": []},
            "https://example.com/contact": {
                "url": "https://example.com/contact", "title": "Contact",
                "headings": [], "meta_description": "",
                "text": "Call us by phone. Complaints and reviews answered.",
                "links": []},
        }

    def test_bundle_reads_public_detail_pages_same_host_only(self):
        from agent import fetch_website_bundle
        pages = self._pages()
        bundle = fetch_website_bundle(
            "https://example.com", page_fetcher=lambda u: pages[u])
        urls = [pg["url"] for pg in bundle["pages"]]
        self.assertIn("https://example.com/pricing", urls)
        self.assertIn("https://example.com/contact", urls)
        self.assertNotIn("https://example.com/login", urls)
        self.assertFalse(any("other.example" in u for u in urls))

    def test_evidence_sourced_and_competitors_not_guessed(self):
        from agent import process_request
        pages = self._pages()
        from agent import fetch_website_bundle
        report = process_request(
            {"brand": "Example Logistics", "website": "https://example.com",
             "unit": "order", **EXPLICIT, "volume_per_day": 350,
             "manual_minutes_per_unit": 8, "target_minutes_per_unit": 4},
            fetcher=lambda u: fetch_website_bundle(
                u, page_fetcher=lambda x: pages[x]),
            researcher=lambda *a: None)
        self.assertEqual(report["status"], "modelled")
        self.assertTrue(report["pages_checked"])
        self.assertTrue(all(e["source"].startswith("https://")
                            for e in report["evidence"]))
        self.assertEqual(report["competitors"], [])
        self.assertTrue(report["workflow_inference"])
        self.assertIn("inference", report["workflow_inference"][0]["basis"])
        md = render_markdown(report)
        for needle in ("Public pages checked", "Evidence (sourced",
                       "Competitors", "Research returned no competitors",
                       "Workflow inference", "Estimated cost drivers", "Basis:"):
            self.assertIn(needle, md)

    def test_competitor_only_when_explicitly_named(self):
        from agent import extract_competitors
        self.assertEqual(extract_competitors("We deliver fast in Lagos."), [])
        found = extract_competitors("Competitor: FastDispatch, CityRiders.")
        self.assertEqual([c["name"] for c in found],
                         ["FastDispatch", "CityRiders"])

    def test_portfolio_bundle_still_refused_with_evidence(self):
        from agent import process_request
        report = process_request(
            {"brand": "Muiz Anthony", "website": "https://example.com",
             **EXPLICIT},
            fetcher=lambda u: {"pages": [{
                "url": u, "title": "Muiz Anthony Portfolio", "headings": [],
                "meta_description": "", "text": PORTFOLIO_TEXT, "links": []}],
                "text": PORTFOLIO_TEXT})
        self.assertIsNone(report["cost_model"])
        self.assertEqual(report["site_classification"]["site_type"],
                         "personal portfolio")
        self.assertTrue(report["evidence"])


class FetchPageRegressionTests(CacheClearingTestCase):
    def test_fetch_page_parses_links_and_bundle_follows_them(self):
        # Regression: live fetch_error "name 'links' is not defined".
        import agent
        from unittest.mock import patch
        html_pages = {
            "https://example.com": (
                "<html><head><title>Muiz Anthony Portfolio</title></head>"
                "<body><h1>Portfolio</h1><p>About me. My projects. "
                "Hire me. Resume.</p>"
                '<a href="/about">About</a>'
                '<a href="https://other.example/x">Other</a>'
                "</body></html>"),
            "https://example.com/about": (
                "<html><head><title>About</title></head><body>"
                "<p>About me, portfolio of projects.</p></body></html>"),
        }

        class FakeResponse:
            def __init__(self, url):
                self._url = url
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False
            def geturl(self):
                return self._url
            def read(self, n=-1):
                return html_pages[self._url].encode()

        class FakeOpener:
            def open(self, request, timeout=None):
                return FakeResponse(request.full_url)

        with patch.object(agent, "_assert_public_url", lambda url: None), \
                patch.object(agent.urllib.request, "build_opener",
                             lambda *a, **k: FakeOpener()):
            page = agent.fetch_page("https://example.com")
            self.assertEqual(page["title"], "Muiz Anthony Portfolio")
            self.assertIn({"url": "https://example.com/about",
                           "label": "About"}, page["links"])
            bundle = agent.fetch_website_bundle("https://example.com")
            self.assertEqual([p["url"] for p in bundle["pages"]],
                             ["https://example.com",
                              "https://example.com/about"])
            report = agent.process_request(
                {"brand": "Muiz Anthony Portfolio",
                 "website": "https://example.com"})
        self.assertIsNone(report["cost_model"])
        self.assertEqual(report["site_classification"]["site_type"],
                         "personal portfolio")
        self.assertNotIn("fetch_error", report)


class NarrativeProviderTests(CacheClearingTestCase):
    def _refusal(self):
        from agent import process_request
        return process_request(
            {"brand": "Muiz Anthony Portfolio",
             "website": "https://muizanthonyportfolio.vercel.app"},
            fetcher=lambda url: PORTFOLIO_TEXT,
            researcher=lambda *a: None)

    def test_gateway_discovery_parses_connected_only(self):
        from agent import _gateway_from_find_result
        good = {"match": "connected", "connector": {
            "gateway_base_url":
            "http://sprite.internal/v1/gateway/custom_api/conn_123"}}
        self.assertEqual(_gateway_from_find_result(good),
                         "http://sprite.internal/v1/gateway/custom_api/conn_123")
        restricted = {"match": "restricted", "connector": {
            "gateway_base_url":
            "http://sprite.internal/v1/gateway/custom_api/conn_123"}}
        self.assertIsNone(_gateway_from_find_result(restricted))
        evil = {"match": "connected", "connector": {
            "gateway_base_url": "https://evil.example/v1/gateway/x/y"}}
        self.assertIsNone(_gateway_from_find_result(evil))

    def test_env_gateway_override_no_key_needed(self):
        import agent
        with unittest.mock.patch.dict(os.environ, {
                "COST_OPS_CONNECTOR_GATEWAY_BASE_URL":
                "http://sprite.internal/v1/gateway/custom_api/conn_9"}):
            self.assertEqual(
                agent.discover_connector_gateway(),
                "http://sprite.internal/v1/gateway/custom_api/conn_9")

    def test_deepseek_call_sends_no_authorization(self):
        import agent
        seen = {}
        def fake_post(url, payload, headers):
            seen.update(url=url, payload=payload, headers=headers)
            return {"choices": [{"message": {"content":
                    "No cost model was built. Evidence [E1] shows a "
                    "portfolio, so supply an operation and explicit "
                    "inputs before costing anything at all."}}]}
        with unittest.mock.patch.object(agent, "_post_json", fake_post):
            text = agent.deepseek_connector_narrative(
                self._refusal(),
                gateway="http://sprite.internal/v1/gateway/custom_api/conn_9")
        self.assertIn("[E1]", text)
        self.assertTrue(seen["url"].endswith("/chat/completions"))
        self.assertNotIn("Authorization", seen["headers"])
        self.assertEqual(seen["payload"]["model"], "deepseek-chat")
        prompt = seen["payload"]["messages"][0]["content"]
        self.assertIn("cost_model is null", prompt)
        self.assertIn("[E1]", prompt)

    def test_sprites_gemini_gateway_default_and_env_override(self):
        import agent
        seen = []
        def fake_post(url, payload, headers):
            seen.append((url, payload, headers))
            return {"candidates": [{"content": {"parts": [
                {"text": "No cost model. Evidence [E1] is a portfolio. "},
                {"text": "Supply explicit operational inputs first."}]}}]}
        with unittest.mock.patch.object(agent, "_post_json", fake_post), \
                unittest.mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("SPRITES_GEMINI_GATEWAY", None)
            text = agent.sprites_gemini_narrative(self._refusal())
        self.assertIn("[E1]", text)
        self.assertEqual(seen[0][0],
            "http://sprite.internal/v1/gateway/gemini/"
            "Am57Fr8X0f48ZWLPYBy6Dg/v1beta/models/"
            "gemini-3.5-flash-lite:generateContent")
        self.assertEqual(seen[0][2], {})
        self.assertIn("cost_model is null",
                      seen[0][1]["contents"][0]["parts"][0]["text"])
        with unittest.mock.patch.object(agent, "_post_json", fake_post), \
                unittest.mock.patch.dict(os.environ, {
                    "SPRITES_GEMINI_GATEWAY":
                    "http://sprite.internal/v1/gateway/gemini/other/",
                    "GEMINI_MODEL": "gemini-test"}):
            agent.sprites_gemini_narrative(self._refusal())
        self.assertEqual(seen[1][0],
            "http://sprite.internal/v1/gateway/gemini/other/v1beta/"
            "models/gemini-test:generateContent")

    def test_sprites_gemini_is_first_auto_route(self):
        import agent
        good = lambda r: ("No cost model. Evidence [E1] shows a portfolio, "
                          "so explicit operational inputs are required.")
        with unittest.mock.patch.object(
                agent, "sprites_gemini_narrative", good), \
                unittest.mock.patch.dict(
                    os.environ, {"COST_OPS_MODEL_PROVIDER": "auto"}):
            result = agent.model_narrative(self._refusal())
        self.assertEqual(result["provider"], "sprites-gemini-connector")

    def test_invented_costs_in_narrative_rejected(self):
        import agent
        report = self._refusal()
        self.assertFalse(agent.narrative_is_honest(
            "Evidence [E1] aside, this saves ₦500 per enquiry and "
            "₦20,000 per month easily for the owner.", report))
        self.assertFalse(agent.narrative_is_honest(
            "A long narrative with no evidence citation at all, just "
            "confident claims about the business and its workflow.",
            report))
        with unittest.mock.patch.dict(
                os.environ, {"COST_OPS_MODEL_PROVIDER": "none"}):
            result = agent.model_narrative(report)
        self.assertIn("deterministic", result["provider"])
        self.assertIn("No cost model", result["text"])
        self.assertNotIn("₦", result["text"])

    def test_dishonest_model_output_falls_back(self):
        import agent
        report = self._refusal()
        bad = lambda r: ("[E1] Great news, saving ₦999 per enquiry, "
                         "about ₦50,000 per month, guaranteed.")
        with unittest.mock.patch.object(
                agent, "deepseek_connector_narrative", bad), \
                unittest.mock.patch.dict(
                    os.environ, {"COST_OPS_MODEL_PROVIDER": "deepseek"}):
            result = agent.model_narrative(report)
        self.assertIn("rejected", result["provider"])
        self.assertEqual(result["rejected_providers"],
                         ["deepseek-connector"])
        self.assertNotIn("₦999", result["text"])

    def test_process_request_narrative_opt_in(self):
        from agent import process_request
        with unittest.mock.patch.dict(
                os.environ, {"COST_OPS_MODEL_PROVIDER": "none"}):
            report = process_request(
                {"brand": "Muiz Anthony Portfolio",
                 "website": "https://muizanthonyportfolio.vercel.app",
                 "narrative": True},
                fetcher=lambda url: PORTFOLIO_TEXT,
                researcher=lambda *a: None)
        self.assertIsNone(report["cost_model"])
        self.assertIn("No cost model", report["narrative"]["text"])
        self.assertTrue(report["narrative"]["citations"])

    def test_provider_status_never_exposes_key(self):
        import agent
        with unittest.mock.patch.dict(os.environ, {
                "GEMINI_API_KEY": "secret-value-must-not-appear",
                "COST_OPS_CONNECTOR_DISCOVERY": "off"}):
            agent._discovery_cache.clear()
            status = agent.provider_status()
        self.assertTrue(status["gemini_key_configured"])
        self.assertNotIn("secret-value-must-not-appear", json.dumps(status))


class DemoUiTests(CacheClearingTestCase):
    def test_sample_buttons_present_and_no_form_defaults(self):
        from agent import FORM_HTML
        self.assertIn("sample-portfolio", FORM_HTML)
        self.assertIn("portfolio refusal", FORM_HTML)
        self.assertIn("sample-logistics", FORM_HTML)
        self.assertIn("fictional logistics", FORM_HTML)
        self.assertIn("FICTIONAL DEMO DATA", FORM_HTML)
        self.assertNotIn('value="350"', FORM_HTML)

    def test_result_html_refusal_and_modelled(self):
        import agent
        # Hermetic even inside a Sprite with a real connector attached.
        env = unittest.mock.patch.dict(
            os.environ, {"COST_OPS_MODEL_PROVIDER": "none"})
        env.start(); self.addCleanup(env.stop)
        refusal = agent.process_request(
            {"brand": "Muiz Anthony Portfolio",
             "website": "https://muizanthonyportfolio.vercel.app",
             "narrative": True},
            fetcher=lambda url: PORTFOLIO_TEXT,
            researcher=lambda *a: None)
        page = agent.render_result_html(refusal)
        self.assertIn("No cost model. Honest refusal.", page)
        self.assertIn("Evidence (sourced)", page)
        self.assertIn("[E1]", page)
        modelled = agent.process_request(
            {"brand": "Fictional Logistics Co (demo sample)",
             "notes": "Logistics delivery dispatch rider courier. "
                      "WhatsApp intake, delay, no rider, spreadsheet.",
             "unit": "order", "narrative": True,
             **EXPLICIT, "volume_per_day": 350,
             "manual_minutes_per_unit": 8, "target_minutes_per_unit": 4},
            researcher=lambda *a: None)
        self.assertEqual(modelled["status"], "modelled")
        page = agent.render_result_html(modelled)
        self.assertIn("₦453.33", page)
        self.assertIn("Conservative saving", page)


GROUNDED_RESEARCH = {
    "mode": "grounded", "provider": "sprites-gemini-connector",
    "identified": True, "operational": True, "workflow_type": "food",
    "website": "https://heyfood.example",
    "summary": "Food delivery platform. Orders by app, rider assignment, "
               "1200 orders per day across Lagos.",
    "evidence": [{"snippet": "Food delivery with rider assignment",
                  "source": "https://source.example/heyfood"}],
    "competitors": [{"name": "Chowdeck",
                     "source": "https://source.example/heyfood"}],
    "scale_signals": ["1200 orders per day"],
    "estimates": {
        "volume_per_day": {"range": [700, 1200, 1800],
                           "rationale": "Stated daily order scale."},
        "manual_minutes_per_unit": {"range": [3, 5, 8],
                                    "rationale": "Exception handling."}},
    "sources": [{"url": "https://source.example/heyfood",
                 "title": "Heyfood profile"}],
    "note": "Grounded in web sources.",
}


class NameFirstResearchTests(CacheClearingTestCase):
    def test_name_only_grounded_research_models_and_fetches_found_site(self):
        from agent import process_request
        fetched = []
        def fake_fetch(url):
            fetched.append(url)
            return ("Food restaurant menu order delivery rider. "
                    "Order now, opening hours, customers.")
        report = process_request({"brand": "Heyfood"}, fetcher=fake_fetch,
                                 researcher=lambda *a: dict(GROUNDED_RESEARCH))
        self.assertEqual(fetched, ["https://heyfood.example"])
        self.assertEqual(report["status"], "modelled")
        self.assertEqual(report["workflow_type"], "food")
        self.assertEqual(report["research"]["mode"], "grounded")
        self.assertEqual(report["estimates"]["drivers"]
                         ["volume_per_day"]["base"], 1200)
        self.assertIn("Chowdeck",
                      [c["name"] for c in report["competitors"]])
        self.assertTrue(any("source.example" in e["source"]
                            for e in report["evidence"]))
        json.dumps(report)  # scenarios must not be circular
        md = render_markdown(report)
        for needle in ("Independent research", "Estimated cost drivers",
                       "low / base / high", "50% haircut"):
            self.assertIn(needle, md)

    def test_name_only_knowledge_research_labelled_unverified(self):
        from agent import process_request
        research = dict(GROUNDED_RESEARCH, mode="knowledge_unverified",
                        website="", sources=[],
                        note="Gemini model knowledge, UNVERIFIED.")
        report = process_request({"brand": "Heyfood"},
                                 researcher=lambda *a: research)
        self.assertEqual(report["status"], "modelled")
        self.assertTrue(any("UNVERIFIED" in g
                            for g in report["evidence_gaps"]))
        # Knowledge-mode competitors survive, labelled likely/UNVERIFIED.
        self.assertEqual([c["name"] for c in report["competitors"]],
                         ["Chowdeck"])
        self.assertIn("UNVERIFIED", report["competitors"][0]["label"])

    def test_chowdeck_obvious_competitors_from_knowledge(self):
        from agent import process_request, render_result_html, research_prompt
        research = dict(
            GROUNDED_RESEARCH, mode="knowledge_unverified", website="",
            sources=[], summary="Nigerian food delivery platform.",
            competitors=[
                {"name": "Glovo",
                 "basis": "similar multi-city scale, both deliver food "
                          "in Lagos and Abuja for app-ordering customers",
                 "source": "model knowledge"},
                {"name": "Jumia Food",
                 "basis": "comparable national scale, same Nigerian "
                          "cities and restaurant-delivery customers",
                 "source": "model knowledge"},
                {"name": "Chowdeck", "basis": "self", "source": ""}],
            note="Gemini model knowledge, UNVERIFIED.")
        report = process_request({"brand": "Chowdeck"},
                                 researcher=lambda *a: research)
        names = [c["name"] for c in report["competitors"]]
        self.assertEqual(names, ["Glovo", "Jumia Food"])  # self dropped
        self.assertTrue(all("likely competitor" in c["label"] and
                            "UNVERIFIED" in c["label"]
                            for c in report["competitors"]))
        self.assertIn("never used in the cost maths",
                      report["competitors_note"])
        md = render_markdown(report)
        self.assertIn("Glovo [likely competitor", md)
        self.assertIn("Glovo", render_result_html(report))
        prompt = research_prompt("Chowdeck")
        self.assertIn("REQUIRED list of 2-5", prompt)
        self.assertIn("Do NOT leave it", prompt)
        # Similar scale + same areas + same customer/job, basis states it.
        self.assertIn("similar scale", prompt)
        self.assertIn("same geography/areas served", prompt)
        self.assertIn("same customer and job-to-be-done", prompt)
        self.assertIn("Basis MUST state the scale match and the area "
                      "match", prompt)
        self.assertIn("Exclude global giants and tiny local players",
                      prompt)
        self.assertIn("similar scale", report["competitors_note"])
        self.assertIn("scale", report["competitors"][0]["basis"])

    def test_name_only_unidentified_refused(self):
        from agent import process_request
        report = process_request(
            {"brand": "Zqx Unknown Holdings"},
            researcher=lambda *a: {
                "mode": "knowledge_unverified", "identified": False,
                "operational": False, "workflow_type": "", "website": "",
                "summary": "Cannot identify.", "evidence": [],
                "competitors": [], "scale_signals": [], "estimates": {},
                "sources": [], "note": "UNVERIFIED"})
        self.assertIsNone(report["cost_model"])
        self.assertEqual(report["status"], "needs_qualification")

    def test_manual_override_wins_every_scenario(self):
        from agent import process_request
        report = process_request(
            {"brand": "Example Logistics", "volume_per_day": 999,
             "notes": "Logistics delivery dispatch rider courier WhatsApp"},
            researcher=lambda *a: None)
        driver = report["estimates"]["drivers"]["volume_per_day"]
        self.assertEqual((driver["low"], driver["base"], driver["high"]),
                         (999, 999, 999))
        self.assertTrue(driver["overridden"])
        for scen in report["cost_model"]["scenarios"].values():
            self.assertEqual(scen["units_per_month"], 999 * 26)

    def test_crossing_researched_ranges_are_clamped_not_errors(self):
        from agent import estimate_drivers
        research = {
            "mode": "knowledge_unverified", "workflow_type": "logistics",
            "estimates": {
                "manual_minutes_per_unit": {"range": [2, 3, 4]},
                "target_minutes_per_unit": {"range": [5, 6, 7]},
            },
        }
        base, estimates, scenarios = estimate_drivers(
            Inputs(brand="Crossing Co"), "logistics", "delivery",
            research)
        target = estimates["drivers"]["target_minutes_per_unit"]
        self.assertEqual(
            (target["low"], target["base"], target["high"]),
            (1.8, 2.7, 3.6))
        self.assertTrue(estimates["range_repairs"])
        for scenario in scenarios.values():
            self.assertLessEqual(
                scenario.target_minutes_per_unit,
                scenario.manual_minutes_per_unit * 0.9)
        self.assertEqual(base.target_minutes_per_unit, 2.7)

    def test_low_scenario_crossing_pair_is_clamped(self):
        from agent import estimate_drivers
        research = {
            "mode": "knowledge_unverified", "workflow_type": "logistics",
            "estimates": {
                "manual_minutes_per_unit": {"range": [2, 10, 20]},
                "target_minutes_per_unit": {"range": [1, 5, 15]},
            },
        }
        _, _, scenarios = estimate_drivers(
            Inputs(brand="Crossing Co"), "logistics", "delivery",
            research)
        # Low pairs manual-low (2) with target-high (15): clamp to 1.8.
        self.assertEqual(scenarios["low"].manual_minutes_per_unit, 2)
        self.assertAlmostEqual(
            scenarios["low"].target_minutes_per_unit, 1.8)
        self.assertEqual(scenarios["base"].target_minutes_per_unit, 5)
        self.assertEqual(scenarios["high"].target_minutes_per_unit, 1)

    def test_single_override_crossing_estimate_is_repaired(self):
        from agent import estimate_drivers
        research = {
            "mode": "knowledge_unverified", "workflow_type": "logistics",
            "estimates": {
                "manual_minutes_per_unit": {"range": [2, 3, 4]},
                "target_minutes_per_unit": {"range": [5, 6, 7]},
            },
        }
        # Manual override only: researched target clamps under it.
        _, _, scenarios = estimate_drivers(
            Inputs(brand="Crossing Co", manual_minutes_per_unit=2,
                   supplied_fields=("manual_minutes_per_unit",)),
            "logistics", "delivery", research)
        for scenario in scenarios.values():
            self.assertEqual(scenario.manual_minutes_per_unit, 2)
            self.assertLessEqual(scenario.target_minutes_per_unit, 1.8)
        # Target override only: exact target wins, manual range lifts.
        _, _, scenarios = estimate_drivers(
            Inputs(brand="Crossing Co", target_minutes_per_unit=10,
                   supplied_fields=("target_minutes_per_unit",)),
            "logistics", "delivery", research)
        for scenario in scenarios.values():
            self.assertEqual(scenario.target_minutes_per_unit, 10)
            self.assertGreaterEqual(
                scenario.manual_minutes_per_unit, 10 / 0.9)

    def test_both_overrides_invalid_friendly_ui_not_raw_json(self):
        from agent import FORM_HTML, _error_response, process_request
        with self.assertRaisesRegex(
                ValueError, "target minutes override is higher"):
            process_request(
                {"brand": "Example Logistics",
                 "manual_minutes_per_unit": 4,
                 "target_minutes_per_unit": 8,
                 "notes": "Logistics delivery dispatch rider courier"},
                researcher=lambda *a: None)
        body, content_type, status = _error_response(
            "/teardown", ValueError(
                "Your target minutes override is higher than your "
                "manual minutes override."))
        self.assertEqual(status, 400)
        self.assertIn("text/html", content_type)
        self.assertIn(b"Check your inputs", body)
        self.assertNotIn(b'{"error"', body)
        self.assertIn('id="form-error"', FORM_HTML)
        self.assertIn("target minutes override is higher", FORM_HTML)

    def test_knowledge_first_no_grounding_call_when_identified(self):
        import agent
        seen = []
        def fake_post(url, payload, headers):
            seen.append((url, payload, headers))
            return {"candidates": [{
                "content": {"parts": [{"text": json.dumps({
                    "identified": True, "operational": True,
                    "workflow_type": "food", "website": "",
                    "summary": "Food delivery.", "evidence": [],
                    "competitors": [], "scale_signals": [],
                    "estimates": {}})}]},
                "groundingMetadata": {"groundingChunks": [
                    {"web": {"uri": "https://source.example/x",
                             "title": "Source X"}}]}}]}
        with unittest.mock.patch.object(agent, "_post_json", fake_post), \
                unittest.mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("COST_OPS_RESEARCH", None)
            os.environ.pop("COST_OPS_MODEL_PROVIDER", None)
            research = agent.gemini_research("Heyfood")
        # Knowledge identified it: exactly one call, no google_search
        # tool spent, honestly labelled UNVERIFIED, sources dropped.
        self.assertEqual(len(seen), 1)
        self.assertNotIn("tools", seen[0][1])
        self.assertEqual(research["mode"], "knowledge_unverified")
        self.assertIn("UNVERIFIED", research["note"])
        self.assertEqual(research["sources"], [])
        self.assertEqual(seen[0][2], {})  # no credential header

    def test_knowledge_success_spends_no_grounded_call(self):
        import agent
        calls = []
        def fake_post(url, payload, headers):
            calls.append(payload)
            if "tools" in payload:
                return None  # grounding unsupported
            return {"candidates": [{"content": {"parts": [{"text":
                    json.dumps({"identified": True, "operational": True,
                                "workflow_type": "logistics",
                                "summary": "Delivery company."})} ]}}]}
        with unittest.mock.patch.object(agent, "_post_json", fake_post), \
                unittest.mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("COST_OPS_RESEARCH", None)
            os.environ.pop("COST_OPS_MODEL_PROVIDER", None)
            research = agent.gemini_research("Example Logistics")
        self.assertEqual(len(calls), 1)
        self.assertNotIn("tools", calls[0])
        self.assertEqual(research["mode"], "knowledge_unverified")
        self.assertIn("UNVERIFIED", research["note"])

    def test_direct_gemini_research_when_gateway_unavailable(self):
        # Public Machine: sprite.internal does not resolve, but
        # GEMINI_API_KEY is configured. Research must fall back to the
        # direct Gemini API, grounded, with identical parsing/labels.
        import agent
        seen = []
        def fake_post(url, payload, headers):
            seen.append((url, payload, headers))
            if "sprite.internal" in url:
                return None  # gateway unreachable off-Sprite
            return {"candidates": [{
                "content": {"parts": [{"text": json.dumps({
                    "identified": True, "operational": True,
                    "workflow_type": "food",
                    "website": "https://heyfood.example",
                    "summary": "Food delivery platform.",
                    "evidence": [], "competitors": [],
                    "scale_signals": ["1200 orders per day"],
                    "estimates": {}})}]},
                "groundingMetadata": {"groundingChunks": [
                    {"web": {"uri": "https://source.example/heyfood",
                             "title": "Heyfood profile"}}]}}]}
        env = {"GEMINI_API_KEY": "test-key-not-a-real-secret"}
        with unittest.mock.patch.object(agent, "_post_json", fake_post), \
                unittest.mock.patch.dict(os.environ, env, clear=False):
            os.environ.pop("COST_OPS_RESEARCH", None)
            os.environ.pop("COST_OPS_MODEL_PROVIDER", None)
            research = agent.gemini_research("Heyfood")
        self.assertEqual(research["mode"], "knowledge_unverified")
        self.assertEqual(research["provider"], "gemini-direct")
        self.assertEqual(research["website"], "https://heyfood.example")
        self.assertEqual(research["sources"], [])
        direct = [s for s in seen if "generativelanguage" in s[0]]
        self.assertEqual(len(direct), 1)
        self.assertIn(":generateContent", direct[0][0])
        self.assertNotIn("tools", direct[0][1])
        self.assertEqual(direct[0][2],
                         {"x-goog-api-key": "test-key-not-a-real-secret"})
        # Direct route is tried first when a key is configured, so the
        # unreachable connector gateway is never called at all.
        self.assertIn("generativelanguage", seen[0][0])
        self.assertFalse(any("sprite.internal" in s[0] for s in seen))

    def test_direct_gemini_knowledge_fallback_labelled_unverified(self):
        import agent
        def fake_post(url, payload, headers):
            if "sprite.internal" in url or "tools" in payload:
                return None  # gateway down; grounding quota/unsupported
            return {"candidates": [{"content": {"parts": [{"text":
                    json.dumps({"identified": True, "operational": True,
                                "workflow_type": "food",
                                "summary": "Food delivery."})} ]}}]}
        env = {"GEMINI_API_KEY": "test-key-not-a-real-secret"}
        with unittest.mock.patch.object(agent, "_post_json", fake_post), \
                unittest.mock.patch.dict(os.environ, env, clear=False):
            os.environ.pop("COST_OPS_RESEARCH", None)
            os.environ.pop("COST_OPS_MODEL_PROVIDER", None)
            research = agent.gemini_research("Heyfood")
        self.assertEqual(research["mode"], "knowledge_unverified")
        self.assertEqual(research["provider"], "gemini-direct")
        self.assertIn("UNVERIFIED", research["note"])
        self.assertEqual(research["sources"], [])

    def test_knowledge_direct_identified_connector_never_called(self):
        import agent
        body = {"identified": True, "operational": True,
                "workflow_type": "food", "summary": "Food delivery."}
        def fake_post(url, payload, headers):
            candidate = {"content": {"parts": [
                {"text": json.dumps(body)}]}}
            if "generativelanguage" in url:
                candidate["groundingMetadata"] = {"groundingChunks": [
                    {"web": {"uri": "https://source.example/x",
                             "title": "Source X"}}]}
            return {"candidates": [candidate]}
        env = {"GEMINI_API_KEY": "test-key-not-a-real-secret"}
        with unittest.mock.patch.object(agent, "_post_json", fake_post), \
                unittest.mock.patch.dict(os.environ, env, clear=False):
            os.environ.pop("COST_OPS_RESEARCH", None)
            os.environ.pop("COST_OPS_MODEL_PROVIDER", None)
            research = agent.gemini_research("Heyfood")
        self.assertEqual(research["mode"], "knowledge_unverified")
        self.assertEqual(research["provider"], "gemini-direct")


class PremiumUiTests(CacheClearingTestCase):
    def test_name_first_premium_form(self):
        from agent import FORM_HTML
        for needle in ("Bricolage", "Instrument Sans", "Space Mono",
                       "Business name", "sample-name",
                       "research by name only", "details class=\"overrides\"",
                       "Override my estimates", "estimated if blank",
                       "prefers-reduced-motion", "Researching"):
            self.assertIn(needle, FORM_HTML)
        # Overrides are collapsed, not the main input method.
        self.assertLess(FORM_HTML.index('id="brand"'),
                        FORM_HTML.index('details class="overrides"'))
        self.assertLess(FORM_HTML.index('details class="overrides"'),
                        FORM_HTML.index('id="volume_per_day"'))

    def test_result_dashboard_scenarios_and_estimates(self):
        import agent
        report = agent.process_request(
            {"brand": "Heyfood"}, fetcher=lambda url: (
                "Food restaurant menu order delivery rider order now"),
            researcher=lambda *a: dict(GROUNDED_RESEARCH))
        page = agent.render_result_html(report)
        for needle in ("Where the money leaks", "Estimated drivers",
                       "Conservative monthly saving by scenario", "scenario",
                       "What Gemini found", "Workflow inference",
                       "14-day pilot plan", "Bricolage"):
            self.assertIn(needle, page)


class ConsistencyGuardTests(CacheClearingTestCase):
    """Research type/unit is truth; keyword type never blends drivers."""

    def _research(self, workflow, unit, summary):
        return {"mode": "grounded", "provider": "gemini-direct",
                "identified": True, "operational": True,
                "workflow_type": workflow, "unit": unit, "website": "",
                "summary": summary, "evidence": [], "competitors": [],
                "scale_signals": [], "estimates": {},
                "sources": [{"url": "https://source.example/x",
                             "title": "Source"}], "note": "Grounded."}

    def test_pulse_nigeria_media_not_salon_booking(self):
        from agent import process_request, render_markdown
        # Site text full of salon bait: beauty, hair, booking, spa.
        bait = ("Beauty hair booking appointment spa nails salon "
                "latest posts articles subscribe newsletter advertising "
                "digital media editorial publisher")
        report = process_request(
            {"brand": "Pulse Nigeria", "website": "https://pulse.example"},
            fetcher=lambda url: bait,
            researcher=lambda *a: self._research(
                "digital media", "article",
                "Pulse Nigeria is a digital media platform publishing "
                "articles and advertising campaigns."))
        self.assertEqual(report["status"], "modelled")
        self.assertEqual(report["workflow_type"], "media")
        self.assertEqual(report["inputs"]["unit"], "article")
        self.assertEqual(report["estimates"]["workflow"], "media")
        self.assertEqual(report["estimates"]["unit"], "article")
        drivers = report["estimates"]["drivers"]
        # Media benchmark, not salon (salon base volume 15, minutes 7).
        self.assertEqual(drivers["volume_per_day"]["base"], 60)
        self.assertEqual(drivers["manual_minutes_per_unit"]["base"], 45)
        self.assertIn("media workflow benchmark",
                      drivers["volume_per_day"]["basis"])
        self.assertIn("Editorial", drivers["manual_minutes_per_unit"]
                      ["rationale"])
        md = render_markdown(report)
        self.assertIn("per article", md)
        self.assertNotIn("per booking", md)
        self.assertEqual(report["site_classification"]["site_type"],
                         "media")

    def test_media_wrong_unit_from_research_discarded(self):
        from agent import process_request
        report = process_request(
            {"brand": "Pulse Nigeria"},
            researcher=lambda *a: self._research(
                "media", "booking", "Digital media publisher."))
        self.assertEqual(report["inputs"]["unit"], "article")

    def test_cross_type_research_wins_over_keyword_bait(self):
        from agent import process_request
        bait = ("salon barber spa beauty salon hair salon booking "
                "restaurant food menu kitchen meal order now customers")
        cases = [
            ("logistics", "order", "Logistics delivery company."),
            ("salon", "booking", "A salon taking bookings."),
            ("recruitment", "applicant", "Recruitment agency."),
            ("ecommerce", "order", "Ecommerce store."),
            ("food", "order", "Food delivery platform."),
            ("media", "ad campaign", "Digital media publisher."),
            ("fintech", "transaction", "Fintech payments platform."),
            ("health", "patient visit", "Hospital and clinic group."),
            ("education", "student application", "Education academy."),
        ]
        for workflow, unit, summary in cases:
            with self.subTest(workflow=workflow):
                report = process_request(
                    {"brand": f"Example {workflow}",
                     "website": "https://example.example"},
                    fetcher=lambda url: bait,
                    researcher=lambda *a, w=workflow, u=unit, s=summary:
                        self._research(w, u, s))
                self.assertEqual(report["workflow_type"], workflow)
                self.assertEqual(report["inputs"]["unit"], unit)
                self.assertEqual(report["estimates"]["workflow"], workflow)
                self.assertIn(f"{workflow} workflow benchmark",
                              report["estimates"]["drivers"]
                              ["volume_per_day"]["basis"])

    def test_research_portfolio_refuses_despite_salon_bait(self):
        from agent import process_request
        report = process_request(
            {"brand": "Someone", "website": "https://someone.example"},
            fetcher=lambda url: "salon barber spa booking order now",
            researcher=lambda *a: {
                **self._research("personal portfolio", "",
                                 "A personal portfolio."),
                "operational": False})
        self.assertIsNone(report["cost_model"])
        self.assertEqual(report["workflow_type"], "personal portfolio")

    def test_mismatched_research_estimates_never_blend(self):
        import agent
        inp = agent.Inputs(brand="Pulse Nigeria")
        _, estimates, _ = agent.estimate_drivers(
            inp, "media", "digital media",
            {"mode": "grounded", "workflow_type": "salon",
             "unit": "booking",
             "estimates": {"volume_per_day": {"range": [5, 15, 40],
                                              "rationale": "salon"}}})
        self.assertEqual(estimates["unit"], "article")
        self.assertEqual(estimates["drivers"]["volume_per_day"]["base"], 60)


class OutsideInTriangulationTests(CacheClearingTestCase):
    RESEARCH = {
        "mode": "knowledge_unverified", "identified": True,
        "operational": True, "workflow_type": "food", "unit": "order",
        "website": "https://heyfood.example",
        "summary": "Food delivery, 500 orders per day, 3 locations.",
        "evidence": [], "sources": [], "note": "UNVERIFIED",
        "scale_signals": [{"signal": "app downloads", "value": "100k+",
                           "source": "model knowledge"}],
        "pricing": {"basket_range": [3000, 5000, 8000],
                    "take_rate_percent_range": [10, 15, 20],
                    "basis": "Menu basket x commission", "source": "model knowledge"},
        "headcount_signals": {"employees_range": [50, 120, 300],
                              "support_ops_hiring": True,
                              "open_roles": [{"title": "Customer Support Officer",
                                              "count": 2, "source": "model knowledge"}]},
        "process_observation": {"support_channels": ["WhatsApp", "email"],
                                "visible_steps": ["order", "pay", "track"],
                                "refund_policy": "Refund within 48 hours"},
        "review_signals": {"rating_out_of_5": 3.8, "review_count": 1200,
                           "complaint_themes": ["delay", "refund"],
                           "failure_signal": "Delays dominate reviews"},
        "competitors": [{"name": "Chowdeck", "basis": "similar scale, same Lagos areas",
                         "source": "model knowledge",
                         "website": "https://chowdeck.example"}],
        "estimates": {},
    }
    TARGET = ("Food restaurant menu order now delivery rider checkout "
              "track your order. WhatsApp us, call us, email support. "
              "Refund policy: refunds within 48 hours. Delivery fee ₦800. "
              "Meals from ₦3,500. 4.1 out of 5, 2,400 reviews. "
              "Complaints: delayed delivery, no rider, refund not paid. "
              "We are hiring Customer Support Officer and Operations "
              "Associate. 120 employees, 3 locations, 500 orders per day.")

    def test_signals_revenue_cap_and_competitor_fetch_compare(self):
        from agent import process_request, render_markdown, render_result_html
        fetched = []
        def fake_fetch(url):
            fetched.append(url)
            if "chowdeck" in url:
                return ("Food order now checkout pay online track your order "
                        "live chat help centre FAQ refund policy")
            return self.TARGET
        report = process_request({"brand": "Heyfood"}, fetcher=fake_fetch,
                                 researcher=lambda *a: dict(self.RESEARCH))
        self.assertEqual(fetched, ["https://heyfood.example",
                                   "https://chowdeck.example"])
        sig = report["outside_in_signals"]
        self.assertIn("UNVERIFIED", sig["pricing"]["label"])
        self.assertTrue(sig["scale"]["signals"])
        self.assertIn("WhatsApp", sig["process"]["fetched"]["support_channels"])
        self.assertTrue(sig["process"]["fetched"]["refund_policy"])
        self.assertTrue(sig["headcount"]["fetched"]["support_ops_hiring"])
        self.assertIn("delay", sig["reviews"]["fetched"]["complaint_themes"])
        # basket 5000 x take 15% = 750 revenue cap, deterministic
        self.assertEqual(report["revenue_sanity"]["revenue_per_unit_range"],
                         [300.0, 750.0, 1600.0])
        self.assertIn(report["revenue_sanity"]["status"],
                      ("ok", "tight", "warning", "critical"))
        comp = report["competitor_compare"]
        self.assertEqual(comp["status"], "fetched")
        self.assertTrue(comp["differences"])
        drivers = report["estimates"]["drivers"]
        self.assertIn("Scale signals", drivers["volume_per_day"]["rationale"])
        self.assertIn("Process observation",
                      drivers["manual_minutes_per_unit"]["rationale"])
        self.assertIn("Review mining", drivers["failure_rate"]["rationale"])
        self.assertIn("Headcount signal", drivers["wage_per_hour"]["rationale"])
        md, page = render_markdown(report), render_result_html(report)
        for needle in ("Outside-in triangulation", "Revenue sanity cap",
                       "Competitor workflow compare", "Review mining"):
            self.assertIn(needle, md)
            self.assertIn(needle, page)
        json.dumps(report)

    def test_revenue_cap_critical_warns_without_changing_maths(self):
        import agent
        research = dict(self.RESEARCH, website="",
                        pricing={"revenue_per_unit_range": [10, 20, 30],
                                 "basis": "tiny fee", "source": "model knowledge"},
                        competitors=[])
        report = agent.process_request(
            {"brand": "Heyfood", "notes": self.TARGET},
            researcher=lambda *a: research)
        self.assertEqual(report["revenue_sanity"]["status"], "critical")
        self.assertTrue(any("Revenue sanity" in g
                            for g in report["evidence_gaps"]))
        self.assertGreater(report["cost_model"]["current_total_per_unit"], 30)

    def test_research_prompt_and_parse_structured_signals(self):
        import agent
        prompt = agent.research_prompt("Chowdeck")
        for needle in ("pricing", "revenue_per_unit_range", "take_rate",
                       "headcount_signals", "process_observation",
                       "review_signals", "website (official URL"):
            self.assertIn(needle, prompt)
        parsed = agent._parse_research(json.dumps({
            "identified": True, "operational": True, "workflow_type": "food",
            "pricing": {"revenue_per_unit_range": [100, 200, 300]},
            "headcount_signals": {"support_ops_hiring": True},
            "process_observation": {"support_channels": ["WhatsApp"]},
            "review_signals": {"complaint_themes": ["delay"]},
            "competitors": [{"name": "Glovo", "website": "https://glovo.example"}],
        }), [], grounded=False)
        self.assertEqual(parsed["pricing"]["revenue_per_unit_range"],
                         [100, 200, 300])
        self.assertTrue(parsed["headcount_signals"]["support_ops_hiring"])
        self.assertEqual(parsed["competitors"][0]["website"],
                         "https://glovo.example")


class ResearchFailureTests(CacheClearingTestCase):
    """429/timeout must retry, then say research unavailable, retry.

    Regression: Glovo/Chowdeck name-only runs showed Research: none and
    an insufficient-evidence refusal when Gemini calls had simply
    failed (grounding quota 429 / transient errors swallowed silently).
    """

    def _ok_response(self, body):
        payload = json.dumps({"candidates": [{"content": {"parts": [
            {"text": json.dumps(body)}]}}]}).encode()

        class Resp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return payload
        return Resp()

    def _http_error(self, code):
        import io
        import urllib.error
        return urllib.error.HTTPError(
            "https://generativelanguage.googleapis.com/x", code,
            "err", {"Retry-After": "0"}, io.BytesIO(b"quota body secret"))

    def test_429_then_success_retries_and_models(self):
        import agent
        calls = []
        body = {"identified": True, "operational": True,
                "workflow_type": "food", "unit": "order",
                "summary": "Food delivery platform.", "evidence": [],
                "competitors": [], "scale_signals": [], "estimates": {}}

        def fake_urlopen(request, timeout=30):
            calls.append(request.full_url)
            if len(calls) == 1:
                raise self._http_error(429)
            return self._ok_response(body)

        env = {"GEMINI_API_KEY": "test-key-not-a-real-secret",
               "COST_OPS_RETRY_BACKOFF_SECONDS": "0"}
        with unittest.mock.patch.object(
                agent.urllib.request, "urlopen", fake_urlopen), \
                unittest.mock.patch.dict(os.environ, env, clear=False):
            os.environ.pop("COST_OPS_RESEARCH", None)
            os.environ.pop("COST_OPS_MODEL_PROVIDER", None)
            research = agent.gemini_research("Chowdeck")
        # Grounded direct 429 retried once, then succeeded (knowledge
        # label: grounded call returned no web sources, connector route
        # also tried for grounding and answered the same way... direct
        # success must not be lost either way).
        self.assertGreaterEqual(len(calls), 2)
        self.assertTrue(research["identified"])
        self.assertEqual(research["workflow_type"], "food")
        self.assertNotIn("test-key", json.dumps(research))
        self.assertNotIn("quota body", json.dumps(research))

    def test_persistent_429_says_research_unavailable_retry(self):
        import agent
        calls = []

        def fake_urlopen(request, timeout=30):
            calls.append(request.full_url)
            raise self._http_error(429)

        env = {"GEMINI_API_KEY": "test-key-not-a-real-secret",
               "COST_OPS_RETRY_BACKOFF_SECONDS": "0"}
        with unittest.mock.patch.object(
                agent.urllib.request, "urlopen", fake_urlopen), \
                unittest.mock.patch.dict(os.environ, env, clear=False):
            os.environ.pop("COST_OPS_RESEARCH", None)
            os.environ.pop("COST_OPS_MODEL_PROVIDER", None)
            report = agent.process_request({"brand": "Glovo"})
        # knowledge direct x3, knowledge connector x3,
        # grounded direct x3, grounded connector x3
        # (connector included here: sprite.internal resolves in this
        # test environment and no Fly env is set)
        self.assertEqual(len(calls), 12)
        self.assertIsNone(report["cost_model"])
        self.assertTrue(report["research_unavailable"])
        self.assertEqual(report["research"]["mode"], "none")
        failures = report["research"]["failures"]
        self.assertEqual(len(failures), 4)
        self.assertTrue(all(f["status"] == 429 for f in failures))
        self.assertTrue(all(f["status_class"] == "4xx" for f in failures))
        self.assertTrue(all(f["attempts"] == 3 for f in failures))
        self.assertEqual(
            {(f["provider"], f["research_mode"]) for f in failures},
            {("gemini-direct", "grounded"),
             ("sprites-gemini-connector", "grounded"),
             ("gemini-direct", "knowledge"),
             ("sprites-gemini-connector", "knowledge")})
        verdict = report["plain_verdict"]
        self.assertIn("Research unavailable", verdict)
        self.assertIn("retry", verdict.lower())
        self.assertIn("not a finding", verdict)
        self.assertNotIn("insufficient evidence to model", verdict)
        self.assertNotIn("Not enough evidence", verdict)
        page = agent.render_result_html(report)
        self.assertIn("Research unavailable. Please retry.", page)
        self.assertNotIn("No cost model. Honest refusal.", page)
        md = render_markdown(report)
        self.assertIn("Research unavailable", md)
        self.assertIn("HTTP 429", md)
        blob = json.dumps(report)
        self.assertNotIn("test-key", blob)
        self.assertNotIn("quota body", blob)

    def test_knowledge_timeout_then_grounded_success(self):
        import agent
        calls = []
        body = {"identified": True, "operational": True,
                "workflow_type": "food", "summary": "Food delivery."}

        def fake_post(url, payload, headers):
            calls.append((url, "tools" in payload))
            if "tools" not in payload:
                # Knowledge call: simulate _post_json exhausting
                # timeout retries, so grounded is tried next.
                agent._post_state.failure = agent._failure(
                    "timeout", retryable=True, attempts=3,
                    detail="request timed out")
                return None
            return {"candidates": [{"content": {"parts": [
                {"text": json.dumps(body)}]}}]}

        with unittest.mock.patch.object(agent, "_post_json", fake_post), \
                unittest.mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("COST_OPS_RESEARCH", None)
            os.environ.pop("COST_OPS_MODEL_PROVIDER", None)
            os.environ.pop("GEMINI_API_KEY", None)
            research = agent.gemini_research("Glovo")
        self.assertEqual([c[1] for c in calls], [False, True])
        # Grounded answer carried no web sources: still UNVERIFIED.
        self.assertEqual(research["mode"], "knowledge_unverified")
        self.assertTrue(research["identified"])
        self.assertEqual(research["failures"][0]["kind"], "timeout")
        self.assertEqual(research["failures"][0]["research_mode"],
                         "knowledge")
        self.assertEqual(research["failures"][0]["attempts"], 3)

    def test_supplied_website_classifies_despite_research_failure(self):
        import agent
        failure = agent._research_failure_record([{
            **agent._failure("rate_limited", status=429, retryable=True,
                             attempts=3,
                             detail="HTTP 429 rate limited"),
            "provider": "gemini-direct", "research_mode": "grounded"}])
        report = agent.process_request(
            {"brand": "Chowdeck", "website": "https://chowdeck.example"},
            fetcher=lambda url: (
                "Food restaurant menu order now delivery rider "
                "customers opening hours checkout"),
            researcher=lambda *a: failure)
        self.assertEqual(report["status"], "modelled")
        self.assertEqual(report["workflow_type"], "food")
        self.assertTrue(any("Research unavailable" in g
                            and "429" in g
                            for g in report["evidence_gaps"]))


class QuotaCacheTests(CacheClearingTestCase):
    """Quota burn: 6h cache, knowledge-first, connector skip off-Sprite."""

    BODY = {"identified": True, "operational": True,
            "workflow_type": "food", "unit": "order", "website": "",
            "summary": "Food delivery platform.",
            "evidence": [{"snippet": "Delivers food by rider.",
                          "source": "model knowledge"}],
            "competitors": [], "scale_signals": [], "estimates": {}}

    def _env(self, **extra):
        env = {"GEMINI_API_KEY": "test-key-not-a-real-secret",
               "FLY_APP_NAME": "cost-ops-agent-tony"}
        env.update(extra)
        return env

    def test_research_cache_hit_no_second_call(self):
        import agent
        calls = []

        def fake_post(url, payload, headers):
            calls.append(url)
            return {"candidates": [{"content": {"parts": [
                {"text": json.dumps(self.BODY)}]}}]}

        with unittest.mock.patch.object(agent, "_post_json", fake_post), \
                unittest.mock.patch.dict(os.environ, self._env(),
                                         clear=False):
            os.environ.pop("COST_OPS_RESEARCH", None)
            os.environ.pop("COST_OPS_MODEL_PROVIDER", None)
            first = agent.gemini_research("Chowdeck")
            first["summary"] = "mutated by caller"
            # Same brand, different case/spacing: cache hit, no call,
            # and caller mutation did not poison the cached copy.
            second = agent.gemini_research("  chowdeck ")
        self.assertEqual(len(calls), 1)
        self.assertFalse(first.get("cached"))
        self.assertTrue(second["cached"])
        self.assertEqual(second["cache_ttl_seconds"], 21600)
        self.assertEqual(second["summary"], "Food delivery platform.")
        self.assertFalse(any("sprite.internal" in u for u in calls))

    def test_process_request_repeat_run_makes_no_gemini_calls(self):
        import agent
        calls = []

        def fake_post(url, payload, headers):
            prompt = payload["contents"][0]["parts"][0]["text"]
            calls.append((url, "tools" in payload))
            if "Research this business" in prompt:
                text = json.dumps(self.BODY)
            else:
                text = ("### Evidence\n- Food delivery by rider [E1].\n"
                        "### Inference and Assumptions\n- Estimates are "
                        "UNVERIFIED ranges, not company data.")
            return {"candidates": [{"content": {"parts": [
                {"text": text}]}}]}

        with unittest.mock.patch.object(agent, "_post_json", fake_post), \
                unittest.mock.patch.dict(os.environ, self._env(),
                                         clear=False):
            os.environ.pop("COST_OPS_RESEARCH", None)
            os.environ.pop("COST_OPS_MODEL_PROVIDER", None)
            one = agent.process_request(
                {"brand": "Chowdeck", "narrative": True})
            calls_after_first = len(calls)
            two = agent.process_request(
                {"brand": "Chowdeck", "narrative": True})
        # Cold run: 1 knowledge research + 1 narrative. No grounded
        # call, no connector call. Warm run: zero new calls.
        self.assertEqual(calls_after_first, 2)
        self.assertEqual(len(calls), 2)
        self.assertTrue(all(not grounded for _, grounded in calls))
        self.assertFalse(any("sprite.internal" in u for u, _ in calls))
        self.assertEqual(one["status"], "modelled")
        self.assertEqual(two["status"], "modelled")
        self.assertTrue(two["research"]["cached"])
        self.assertTrue(two["narrative"]["cached"])
        self.assertEqual(one["narrative"]["text"],
                         two["narrative"]["text"])
        self.assertTrue(any("in-memory cache" in g
                            for g in two["evidence_gaps"]))

    def test_grounded_only_when_knowledge_unidentified(self):
        import agent
        calls = []

        def fake_post(url, payload, headers):
            grounded = "tools" in payload
            calls.append(grounded)
            body = (self.BODY if grounded else
                    {"identified": False, "operational": False,
                     "workflow_type": "", "summary": "Unknown."})
            candidate = {"content": {"parts": [
                {"text": json.dumps(body)}]}}
            if grounded:
                candidate["groundingMetadata"] = {"groundingChunks": [
                    {"web": {"uri": "https://source.example/x",
                             "title": "Source X"}}]}
            return {"candidates": [candidate]}

        with unittest.mock.patch.object(agent, "_post_json", fake_post), \
                unittest.mock.patch.dict(os.environ, self._env(),
                                         clear=False):
            os.environ.pop("COST_OPS_RESEARCH", None)
            os.environ.pop("COST_OPS_MODEL_PROVIDER", None)
            research = agent.gemini_research("Obscure Brand")
        self.assertEqual(calls, [False, True])
        self.assertEqual(research["mode"], "grounded")
        self.assertEqual(research["sources"][0]["url"],
                         "https://source.example/x")

    def test_connector_skipped_on_fly_machine_with_direct_key(self):
        import agent
        calls = []

        def fake_post(url, payload, headers):
            calls.append(url)
            agent._post_state.failure = agent._failure(
                "rate_limited", status=429, retryable=True, attempts=3,
                detail="HTTP 429 rate limited")
            return None

        with unittest.mock.patch.object(agent, "_post_json", fake_post), \
                unittest.mock.patch.dict(os.environ, self._env(),
                                         clear=False):
            os.environ.pop("COST_OPS_RESEARCH", None)
            os.environ.pop("COST_OPS_MODEL_PROVIDER", None)
            self.assertTrue(agent._skip_connector_route("auto"))
            research = agent.gemini_research("Glovo")
            status = agent.provider_status()
        # Knowledge + grounded, direct only: no gaierror connector leg.
        self.assertEqual(len(calls), 2)
        self.assertFalse(any("sprite.internal" in u for u in calls))
        self.assertEqual(
            {(f["provider"], f["research_mode"])
             for f in research["failures"]},
            {("gemini-direct", "knowledge"),
             ("gemini-direct", "grounded")})
        self.assertTrue(status["connector_route_skipped"])
        self.assertEqual(status["cache_ttl_seconds"], 21600)

    def test_failures_not_cached_and_ttl_zero_disables(self):
        import agent
        calls = []

        def fake_post(url, payload, headers):
            calls.append(url)
            if len(calls) <= 2:  # knowledge + grounded both fail
                agent._post_state.failure = agent._failure(
                    "rate_limited", status=429, retryable=True,
                    attempts=3, detail="HTTP 429 rate limited")
                return None
            return {"candidates": [{"content": {"parts": [
                {"text": json.dumps(self.BODY)}]}}]}

        with unittest.mock.patch.object(agent, "_post_json", fake_post), \
                unittest.mock.patch.dict(os.environ, self._env(),
                                         clear=False):
            os.environ.pop("COST_OPS_RESEARCH", None)
            os.environ.pop("COST_OPS_MODEL_PROVIDER", None)
            failed = agent.gemini_research("Glovo")
            retried = agent.gemini_research("Glovo")
            self.assertEqual(failed["mode"], "none")
            self.assertTrue(retried["identified"])
            self.assertEqual(len(calls), 3)
            # TTL 0: cache disabled, every run calls again.
            os.environ["COST_OPS_CACHE_TTL_SECONDS"] = "0"
            agent.gemini_research("Glovo")
            self.assertEqual(len(calls), 4)


class CompactMoneyAndVolumeSanityTests(CacheClearingTestCase):
    """Screenshot bug: ₦22,100,000.00 overflowed its metric card."""

    def test_money_compact_screenshot_figures(self):
        from agent import money_compact
        self.assertEqual(money_compact(22_100_000, "NGN"), "₦22.1m")
        self.assertEqual(money_compact(302_250_000, "NGN"), "₦302.25m")
        self.assertEqual(money_compact(574_166.67, "NGN"), "₦574.17k")
        self.assertEqual(money_compact(1_000_000, "NGN"), "₦1m")
        self.assertEqual(money_compact(999_999, "NGN"), "₦1m")
        self.assertEqual(money_compact(2_500_000_000, "NGN"), "₦2.5bn")
        self.assertEqual(money_compact(-22_100_000, "NGN"), "-₦22.1m")
        self.assertEqual(money_compact(22_100_000, "USD"), "$22.1m")
        # Small per-unit figures keep full precision.
        self.assertEqual(money_compact(453.33, "NGN"), "₦453.33")
        self.assertEqual(money_compact(99_999, "NGN"), "₦99,999.00")

    def _huge_report(self):
        import agent
        research = {
            "mode": "knowledge_unverified", "provider": "gemini-direct",
            "identified": True, "operational": True,
            "workflow_type": "food", "unit": "order", "website": "",
            "summary": "Large food delivery platform.",
            "evidence": [], "competitors": [], "scale_signals": [],
            "sources": [], "note": "UNVERIFIED.",
            "estimates": {
                "volume_per_day": {"range": [2000, 20000, 60000],
                                   "rationale": "global scale"},
                "manual_minutes_per_unit": {"range": [3, 5, 9]},
                "target_minutes_per_unit": {"range": [1.5, 2.5, 5]},
                "wage_per_hour": {"range": [1200, 2000, 3500]},
                "failure_rate": {"range": [0.03, 0.06, 0.12]},
                "cost_per_failure": {"range": [800, 1500, 3000]},
            },
        }
        return agent.process_request(
            {"brand": "Glovo",
             "notes": "Food restaurant menu order delivery rider"},
            researcher=lambda *a: research)

    def test_huge_volume_warns_and_cards_are_compact(self):
        import agent
        report = self._huge_report()
        self.assertEqual(report["status"], "modelled")
        vol = report["volume_sanity"]
        self.assertEqual(vol["status"], "warning")
        self.assertGreater(
            report["cost_model"]["conservative_monthly_saving"],
            10_000_000)
        self.assertTrue(any("benchmark high" in w
                            for w in vol["warnings"]))
        self.assertTrue(any("Volume sanity" in g
                            for g in report["evidence_gaps"]))
        self.assertIn("geography",
                      report["qualification_questions"][0])
        page = agent.render_result_html(report)
        # Compact label in the card, exact figure still present.
        self.assertIn(
            agent.money_compact(
                report["cost_model"]["conservative_monthly_saving"],
                "NGN"), page)
        self.assertIn(
            agent.money(
                report["cost_model"]["conservative_monthly_saving"],
                "NGN"), page)
        self.assertIn("Volume sanity warning", page)
        self.assertIn("clamp(1.05rem,3.4vw,1.8rem)", page)
        self.assertIn("minmax(min(165px,100%),1fr)", page)
        self.assertIn("minmax(0,1fr) auto", page)
        self.assertIn("text-overflow:ellipsis", page)
        md = agent.render_markdown(report)
        self.assertIn("Volume sanity [warning]", md)
        json.dumps(report)

    def test_screenshot_scenario_spread_warns(self):
        from agent import volume_sanity
        estimates = {"drivers": {"volume_per_day": {
            "low": 100, "base": 500, "high": 1500,
            "overridden": False}}}
        scenarios = {
            "low": {"conservative_monthly_saving": 574_166.67},
            "base": {"conservative_monthly_saving": 22_100_000},
            "high": {"conservative_monthly_saving": 302_250_000},
        }
        vol = volume_sanity("food", estimates, scenarios,
                            {"scale": {"signals": [], "detected": {}}},
                            "order", "NGN")
        self.assertEqual(vol["status"], "warning")
        self.assertGreater(vol["scenario_spread_ratio"], 500)
        self.assertTrue(any("526x" in w or "Scenario spread" in w
                            for w in vol["warnings"]))
        self.assertTrue(any("₦302.25m" in w for w in vol["warnings"]))

    def test_normal_volume_no_warning_and_override_not_flagged(self):
        from agent import volume_sanity
        scenarios = {
            "low": {"conservative_monthly_saving": 100_000},
            "base": {"conservative_monthly_saving": 500_000},
            "high": {"conservative_monthly_saving": 1_500_000},
        }
        normal = {"drivers": {"volume_per_day": {
            "low": 100, "base": 500, "high": 1500,
            "overridden": False}}}
        vol = volume_sanity("food", normal, scenarios,
                            {"scale": {"signals": [], "detected": {}}},
                            "order", "NGN")
        self.assertEqual(vol["status"], "ok")
        # A user-supplied volume is their known figure: no benchmark
        # warning even when it dwarfs the benchmark.
        override = {"drivers": {"volume_per_day": {
            "low": 20000, "base": 20000, "high": 20000,
            "overridden": True}}}
        vol = volume_sanity("food", override, scenarios,
                            {"scale": {"signals": [], "detected": {}}},
                            "order", "NGN")
        self.assertFalse(any("benchmark high" in w
                             for w in vol["warnings"]))

    def test_volume_vs_footprint_warns(self):
        from agent import volume_sanity
        estimates = {"drivers": {"volume_per_day": {
            "low": 1000, "base": 5000, "high": 9000,
            "overridden": False}}}
        scenarios = {
            "low": {"conservative_monthly_saving": 100_000},
            "base": {"conservative_monthly_saving": 500_000},
            "high": {"conservative_monthly_saving": 900_000},
        }
        vol = volume_sanity(
            "food", estimates, scenarios,
            {"scale": {"signals": [{"signal": "10 riders"}],
                       "detected": {"riders": 10}}},
            "order", "NGN")
        self.assertTrue(any("per rider per day" in w
                            for w in vol["warnings"]))
