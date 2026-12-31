"""Run with uv run --with playwright tests/gui_browser.py. Add --webkit for WebKit."""

import shutil
import sys
import unittest
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

GUI = Path(__file__).resolve().parents[1] / "ori/gui"
URL = "http://ori.test/"


def request(iid, *, mine=True):
    return dict(iid=iid, reference=f"#{iid}", title=f"Request {iid}", author=dict(id="author"),
                mine=mine, draft=False, web_url=f"https://example.org/{iid}",
                version=dict(head="a" * 40, base="b" * 40),
                review=dict(state="running", roles=[], file_interruptions=0,
                            interruptions={}, open=0))


def project(name, *rows, error=None):
    return dict(name=name, account="user", updated_at=100, merge_requests=rows,
                inventory_error=error, errors=[error] if error else [])


class BrowserTest(unittest.TestCase):
    webkit = False

    @classmethod
    def setUpClass(cls):
        runner = cls.enterClassContext(sync_playwright())
        cls.browser = (runner.webkit.launch() if cls.webkit else
                       runner.chromium.launch(executable_path=shutil.which("chromium")))
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        self.page = self.browser.new_page()
        self.addCleanup(self.page.close)
        self.page.route("**/*", self.respond)
        self.find = self.page.locator
        self.workspace = {"more": []}
        self.inspections = []
        self.mr_requests = []
        self.host_revision = "first"
        self.row = dict(request(1), autofix={}, approval={}, rebase=dict(state="current"))
        self.changes = dict(projects=[project("new", self.row)])
        self.reviews = dict(projects=[project("other", request(2, mine=False))])

    def respond(self, route):
        path = urlsplit(route.request.url).path
        if path in ("/changes", "/reviews"):
            self.mr_requests.append((path, route.request.method))
            data = self.reviews if path == "/reviews" else self.changes
            route.fulfill(status=503 if "error" in data else 200,
                          json=dict(reviews=path == "/reviews", file_interruption_limit=6,
                                    roles=["code", "tests", "kernel", "threads"],
                                    observed_at=120, **data))
        elif path.startswith("/workspace/"):
            data = dict(observed_at=120, rows=self.workspace[path.split("/")[-1]])
            if path == "/workspace/hosts":
                data.update(revision=self.host_revision)
            if route.request.method == "POST":
                self.inspections.append(path)
                data.update(inventory=dict(revision=self.host_revision,
                                           rows=self.workspace["hosts"]))
            route.fulfill(json=data)
        elif path == "/pair":
            route.fulfill(json=dict(code="12345678", url="https://phone.test", fingerprint="test"))
        else:
            route.fulfill(path=GUI / (path[1:] or "index.html"))

    def poll(self):
        self.page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")

    def test_phone_pairs_and_returns_to_requested_view(self):
        self.page.set_viewport_size(dict(width=375, height=740))
        submitted = []

        def reviews(route):
            if submitted:
                route.fallback()
            else:
                route.fulfill(status=401, json=dict(error="Pair this phone"))

        def pair(route):
            headers = route.request.headers
            submitted.append((route.request.method, headers.get("x-ori-view"),
                              headers.get("x-ori-code")))
            route.fulfill(json=dict(paired=True))

        self.page.route("**/reviews", reviews)
        self.page.route("**/pair", pair)
        self.page.goto(URL + "#reviews")
        expect(self.find("#login")).to_be_visible()
        self.find("#code").fill("40813527")
        self.find("#login button").click()
        expect(self.find(".ticket .title")).to_have_text("Request 2")
        expect(self.find("#login")).to_be_hidden()
        self.assertEqual(submitted, [("POST", "1", "40813527")])

    def test_phone_keeps_long_requests_in_view_and_returns_focus(self):
        self.page.set_viewport_size(dict(width=320, height=680))
        title = "Разбор " + "x" * 140
        row = dict(self.row, title=title, reference="!" + "7" * 24)
        self.changes["projects"] = [project("ori-" + "a" * 100, row)]
        self.page.goto(URL)
        ticket = self.find(".ticket .title")
        expect(ticket).to_be_visible()
        width = "el => el.scrollWidth - el.clientWidth"
        self.assertLessEqual(self.find("#list").evaluate(width), 1)
        ticket.click()
        expect(self.find("#details h2")).to_have_text(title)
        self.assertLessEqual(self.find("#details .detail-title").evaluate(width), 1)
        self.page.keyboard.press("Escape")
        expect(ticket).to_be_focused()

    def test_phone_search_enter_without_matches_keeps_the_list_active(self):
        self.page.set_viewport_size(dict(width=375, height=740))
        self.page.goto(URL)
        ticket = self.find(".ticket .title")
        expect(ticket).to_be_visible()
        self.find("#find").click()
        search = self.find("#search input")
        search.fill("deadbeef")
        expect(ticket).to_have_count(0)
        search.press("Enter")
        expect(search).to_be_focused()
        search.fill("a" * 10)
        expect(ticket).to_be_visible()
        expect(self.find("#details")).to_be_hidden()
        expect(search).to_be_focused()
        search.press("Enter")
        expect(self.find("#details")).to_be_visible()
        self.page.go_back()
        expect(ticket).to_be_focused()

    def test_poll_restores_the_focused_inspector_control_on_desktop_and_phone(self):
        self.changes["projects"][0]["forge"] = "github"
        self.row["ci"] = dict(current=True, state="passed", url="https://example.org/ci")
        chat = "codex://threads/abc123"
        self.row["autofix"]["chat_url"] = chat
        self.row["history"] = [dict(id=7, chat_url=chat, result="running", created=100)]
        for width, selector in ((1280, ".links a[href^=https]"), (1280, ".desktop-close"),
                                (1280, ".attempt a"), (375, "a:has(.ci)")):
            with self.subTest(width=width, selector=selector):
                self.page.set_viewport_size(dict(width=width, height=740))
                self.page.goto(URL)
                if width == 375:
                    self.find(".ticket .title").click()
                control = self.find("#details " + selector)
                control.focus()
                expect(control).to_be_focused()
                previous = control.element_handle()
                self.poll()
                previous.wait_for_element_state("hidden")
                expect(control).to_be_focused()

    def test_failed_polls_keep_inspector_focus_through_recovery(self):
        self.page.goto(URL)
        close = self.find("#details .desktop-close")
        close.focus()
        for message in ("Cannot read journal", "Still unavailable"):
            self.changes["error"] = message
            self.poll()
            expect(self.find(".detail-notice")).to_contain_text(message)
            expect(self.find("#details h2")).to_have_text("Request 1")
            expect(close).to_be_focused()
        del self.changes["error"]
        self.poll()
        expect(self.find(".detail-notice")).to_be_hidden()
        expect(close).to_be_focused()

    def test_autofix_mode_and_past_activity_in_my_changes(self):
        fix = self.row["autofix"]
        fix.update(selected=True, enabled=True)
        self.page.goto(URL)
        value = self.find("#details .pair").filter(has_text="Autofix").locator("div")
        column = self.find(".row .phase-cell").last
        expect(value).to_have_text("On")
        expect(column).to_have_text("On")
        fix["enabled"] = False
        self.poll()
        expect(value).to_have_text("Paused")
        expect(column).to_have_text("Paused")
        fix["selected"] = False
        self.poll()
        expect(value).to_have_text("Off")
        expect(column).to_have_text("Off")
        fix.update(state="published", result="published", since=100)
        self.poll()
        expect(value).to_contain_text("Published")
        expect(value).to_contain_text("Off")

    def test_phone_pull_refreshes_only_on_vertical_release(self):
        self.page.set_viewport_size(dict(width=375, height=740))
        self.page.goto(URL)
        ticket = self.find(".ticket .title")
        expect(ticket).to_be_visible()
        listing = self.find("#list")
        indicator = self.find("#pull")
        self.assertEqual(listing.evaluate("el => el.scrollTop"), 0)

        def touch(event, x=0, y=0):
            listing.evaluate("""(el, [type, clientX, clientY]) => {
                const event = new Event(type, {bubbles: true, cancelable: true})
                event.touches = type === "touchstart" || type === "touchmove"
                  ? [{ clientX, clientY }] : []
                el.dispatchEvent(event)
            }""", [event, x, y])

        touch("touchstart", 50, 180)
        touch("touchmove", 220, 280)
        expect(indicator).to_be_hidden()
        touch("touchend")
        touch("touchstart", 50, 180)
        touch("touchmove", 55, 280)
        expect(indicator).to_have_text("Release to refresh")
        touch("touchcancel")
        expect(indicator).to_be_hidden()
        touch("touchstart", 50, 180)
        touch("touchmove", 55, 280)
        expect(indicator).to_have_text("Release to refresh")
        self.assertEqual(self.mr_requests, [("/changes", "GET")])
        self.row["title"] = "Refreshed"
        touch("touchend")
        expect(indicator).to_be_hidden()
        expect(ticket).to_have_text("Refreshed")
        self.assertEqual(self.mr_requests, [("/changes", "GET"), ("/changes", "POST")])

    def test_phone_filter_sheet_dismisses_by_keyboard_and_drag(self):
        self.page.set_viewport_size(dict(width=375, height=740))
        self.page.goto(URL)
        filters = self.find("#refine")
        filters.click()
        expect(self.find("#dismiss")).to_be_focused()
        expect(self.find("main")).to_have_js_property("inert", True)
        self.page.keyboard.press("Escape")
        expect(filters).to_be_focused()
        expect(self.find("main")).to_have_js_property("inert", False)
        filters.click()
        handle = self.find("#sheet-head")
        expect(handle).to_be_visible()
        box = handle.bounding_box()
        x, y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
        self.page.mouse.move(x, y)
        self.page.mouse.down()
        self.page.mouse.move(x, y + 125, steps=6)
        self.page.mouse.up()
        expect(self.find("#sidebar")).to_be_hidden()
        expect(filters).to_have_attribute("aria-expanded", "false")

    def test_phone_returns_to_visible_record_after_reloading_past_first_page(self):
        self.page.set_viewport_size(dict(width=375, height=740))
        self.workspace["projects"] = [
            dict(name=f"app-{n:02}", state="READY", checks=[], review="off")
            for n in range(60)
        ]
        self.page.goto(URL + "#projects")
        self.find("#load-more").click()
        item = self.find(".record").nth(50)
        item.click()
        expect(self.find("#facts h2")).to_have_text("app-50")
        self.page.reload()
        expect(self.find("#facts h2")).to_have_text("app-50")
        self.find("[data-return]").click()
        expect(item).to_be_focused()
        expect(item).to_be_in_viewport(ratio=0.95)

    def test_phone_opens_scoped_requests_and_returns_to_project(self):
        self.page.set_viewport_size(dict(width=375, height=740))
        self.workspace["projects"] = [
            dict(name=name, state="READY", revision="a" * 40, checks=[], review="all",
                 capabilities=["review"])
            for name in ("other", "new")
        ]
        self.changes["projects"].append(project("other", dict(self.row, iid=3)))
        self.page.goto(URL + "#projects")
        self.find("#lookup").fill("new")
        self.find(".record").click()
        revision = self.find("#facts [data-copy]")
        expect(revision).to_have_attribute("data-copy", "a" * 40)
        expect(revision).to_contain_text("a" * 9)
        self.find("#facts a").filter(has_text="My changes").click()
        expect(self.find(".ticket")).to_have_count(1)
        expect(self.find("#scope")).to_have_text("new")
        self.page.go_back()
        expect(self.find("#facts h2")).to_have_text("new")
        self.find("[data-return]").click()
        expect(self.find("#inspect")).to_be_hidden()
        self.find("#tabs [data-view=more]").click()
        expect(self.find(".directory a[href='#runs']")).to_be_visible()

    def test_unavailable_project_never_selects_another_projects_request(self):
        self.workspace["projects"] = [dict(name="external", checks=[], capabilities=["dev"])]
        self.page.goto(URL + "#projects")
        expect(self.find("#facts h2")).to_have_text("external")
        expect(self.find("#facts a").filter(has_text="My changes")).to_have_count(0)
        self.page.goto(URL + "#changes?project=external")
        expect(self.find("#list")).to_contain_text("Project external is unavailable")
        expect(self.find(".row")).to_have_count(0)
        expect(self.find("#details")).to_be_hidden()
        self.changes["projects"].append(project("external", dict(self.row, title="Back online")))
        self.poll()
        expect(self.find("#details h2")).to_have_text("Back online")
        expect(self.find(".row")).to_have_count(1)

    def test_blocked_project_still_matches_automation_filters(self):
        self.workspace["projects"] = [
            dict(name="offline", state="BLOCKED", checks=[], review="all",
                 review_existing=True, autofix=True),
            dict(name="manual", state="READY", checks=[], review="off"),
        ]
        self.page.goto(URL + "#projects")
        for facet in ("Monitored", "Autofix"):
            self.find(f"[data-facet={facet}]").click()
            expect(self.find(".record")).to_have_count(1)
            expect(self.find(".record")).to_contain_text("Review all")
            expect(self.find(".record .stamp")).to_have_text("Blocked")
        for field in ("Review existing", "Autofix"):
            fact = self.find("#facts .fact").filter(has_text=field)
            expect(fact.locator("strong")).to_have_text("On")

    def test_job_warns_when_the_delegation_controller_disappears(self):
        self.workspace["jobs"] = [dict(kind="Delegate", id="abc", status="running",
                                       controller="missing", project="app")]
        self.page.goto(URL + "#jobs")
        expect(self.find(".record .stamp.warn")).to_have_text("Controller missing")
        facts = self.find("#facts .fact")
        expect(facts.filter(has_text="Status").locator("strong")).to_have_text("running")
        expect(facts.filter(has_text="Controller").locator("strong")).to_have_text("missing")
        expect(self.find("#facts")).to_contain_text("Check it before resuming")

    def test_missing_host_samples_count_as_unknown(self):
        self.workspace.update(
            hosts=[dict(name=name, recent=[], kunit={}, limits={}) for name in ("busy", "idle")],
            live=[dict(name="busy", state="ONLINE", runs=[], missing=1),
                  dict(name="idle", state="ONLINE", runs=[], missing=0)],
        )
        self.page.goto(URL + "#hosts")
        self.find("[data-probe=live]").click()
        expect(self.find("#totals b")).to_have_text(["2", "2", "0 + 1 unknown"])
        for facet in ("Active", "Issues"):
            self.find(f"[data-facet={facet}]").click()
            expect(self.find(".record")).to_have_count(1)
            expect(self.find(".record")).to_contain_text("0 running + 1 unknown")
            expect(self.find("#facts h2")).to_have_text("busy")

    def test_failed_disk_reading_clears_after_a_successful_probe(self):
        for width in (1280, 375):
            with self.subTest(width=width):
                self.page.set_viewport_size(dict(width=width, height=740))
                sample = dict(name="worker", state="ONLINE", runs=[], missing=0,
                              disk_free_bytes=None, disk_total_bytes=None)
                self.workspace.update(hosts=[dict(name="worker", recent=[], kunit={}, limits={})],
                                      live=[sample])
                self.page.goto(URL + "#hosts")
                self.find("[data-probe=live]").click()
                self.find("[data-facet=Issues]").click()
                self.find(".record").click()
                expect(self.find("#facts")).to_contain_text("Disk reading failed")
                if width == 375:
                    self.find("[data-return]").click()
                sample.update(disk_free_bytes=0, disk_total_bytes=1024)
                self.find("[data-probe=live]").click()
                expect(self.find(".record")).to_have_count(0)
                self.find("[data-facet=All]").click()
                self.find(".record").click()
                disk = self.find("#facts .fact").filter(has_text="Free disk")
                expect(disk.locator("strong")).to_have_text("0 B")

    def test_hosts_inspect_on_demand_and_preserve_both_results(self):
        self.workspace.update(
            hosts=[dict(name="worker", recent=[], kunit={}, limits={})],
            live=[dict(name="worker", state="ONLINE", cpus=4, busy_cpus=2, runs=[])],
            doctor=[dict(name="worker", projects=dict(app="BLOCKED"), runtime="READY",
                         issues=[dict(project="app", requirement="tool")])],
        )
        self.page.goto(URL + "#hosts")
        expect(self.find("#facts h2")).to_have_text("worker")
        self.assertEqual(self.inspections, [])
        self.find("[data-probe=live]").click()
        expect(self.find("#facts .meter")).to_contain_text("50%")
        self.find("[data-probe=doctor]").click()
        self.find("[data-facet=Issues]").click()
        expect(self.find("#facts")).to_contain_text("tool")
        expect(self.find("#facts .meter")).to_contain_text("50%")
        self.assertEqual(self.inspections, ["/workspace/live", "/workspace/doctor"])

    def test_host_probes_replace_reconfigured_hosts_and_drop_old_samples(self):
        worker = dict(name="worker", recent=[], kunit={}, limits={}, target="first")
        self.workspace.update(
            hosts=[worker, dict(worker, name="removed", target="retired")],
            live=[dict(name=name, state="ONLINE", cpus=4, busy_cpus=2, runs=[])
                  for name in ("worker", "removed")],
            doctor=[dict(name="worker", runtime="BLOCKED", issues=[dict(requirement="tool")])],
        )
        self.page.goto(URL + "#hosts")
        self.find("[data-probe=live]").click()
        expect(self.find("#totals b")).to_have_text(["2", "2", "0"])
        self.host_revision = "second"
        self.workspace["hosts"] = [dict(worker, target="second")]
        self.find("[data-probe=doctor]").click()
        expect(self.find("#facts")).to_contain_text("second")
        expect(self.find("#facts")).to_contain_text("tool")
        expect(self.find("#totals b")).to_have_text(["1", "—", "—"])
        expect(self.find("#facts .meter")).to_have_count(0)
        self.host_revision = "third"
        self.workspace["hosts"] = [dict(worker, target="third")]
        self.workspace["live"] = self.workspace["live"][:1]
        self.find("[data-probe=live]").click()
        expect(self.find("#facts")).to_contain_text("third")
        expect(self.find("#facts")).not_to_contain_text("tool")
        expect(self.find("#facts .meter")).to_contain_text("50%")

    def test_stats_selection_and_run_filters_follow_targets_even_with_the_same_label(self):
        targets = ("retired", "current")
        self.workspace.update(
            hosts=[dict(name="worker", host_id="current", recent=[], kunit={}, limits={})],
            usage=[dict(name="worker", host_id=target, groups=[], samples=i)
                   for i, target in enumerate(targets, 1)],
            runs=[dict(id=target, project="app", snapshot=target, scope="check", host="worker",
                       host_id=target, stages=[], failed_stages=[], state="PASS")
                  for target in targets],
        )
        samples = self.find(".fact").filter(has_text="Samples").locator("strong")
        for i, target in enumerate(targets):
            self.page.goto(URL + "#usage")
            self.find(".record").nth(i).click()
            expect(samples).to_have_text(str(i + 1))
            self.find("#facts a").filter(has_text="Browse runs").click()
            expect(self.find("#facts h2")).to_have_text("app · " + target)
            expect(self.find(".record")).to_have_count(1)
            expect(self.find("#scope-link")).to_have_text("worker ×")
        self.page.goto(URL + "#hosts")
        self.find("#facts a").filter(has_text="Host stats").click()
        expect(self.find(".record")).to_have_count(1)
        expect(samples).to_have_text("2")

    def test_host_stats_identify_each_timing_group(self):
        group = dict(project="app", scope="osak", count=1, passed=1, failed=0,
                     cpu_percent=200, memory_bytes=1024)
        groups = [dict(group, plan=["csa"], cpu_weight=100, kunit=None),
                  dict(group, plan=["smatch"], cpu_weight=150, kunit=dict(cpus=2, memory_gib=4)),
                  dict(group, plan=["lint"], passed=0, cpu_percent=0, cpu_weight=0, memory_bytes=0)]
        self.workspace["usage"] = [dict(name="worker", host_id="current", groups=groups)]
        self.page.goto(URL + "#usage")
        for stage, weight, guest in (("csa", "100", "None"), ("smatch", "150", "2 CPUs · 4 GiB"),
                                     ("lint", "—", "None")):
            section = self.find("#facts section").filter(has_text=stage)
            for label, value in (("CPU limit", "200%"), ("CPU weight", weight),
                                 ("Memory limit", "1 KiB")):
                field = section.locator(".fact").filter(has_text=label)
                expect(field.locator("strong")).to_have_text("—" if stage == "lint" else value)
            expect(section).to_contain_text(guest)

    def test_review_replicas_share_a_column_and_keep_their_own_progress(self):
        review = self.reviews["projects"][0]["merge_requests"][0]["review"]
        review.update(roles=[dict(role="code1", complete=True), dict(role="code2", running=True)],
                      file_interruptions=2, interruptions={"code2": 1})
        self.page.goto(URL + "#reviews")
        expect(self.find(".row .slots")).to_have_count(4)
        expect(self.find(".row .role.unassigned")).to_have_count(3)
        expect(self.find("#columns .roles")).to_contain_text("Failed")
        expect(self.find(".row .roles .warn")).to_have_text("2/6")
        expect(self.find(".row .role.complete")).to_have_count(1)
        expect(self.find(".row .role.running sup")).to_have_text("1")
        expect(self.find("#details")).to_contain_text("Code2")
        expect(self.find("#details")).to_contain_text("2/6")
        self.page.set_viewport_size(dict(width=375, height=740))
        expect(self.find(".ticket .signals")).to_contain_text("Failed 2/6")
        expect(self.find(".ticket .role")).to_have_count(2)

    def test_discussion_progress_is_independent_of_file_interruptions(self):
        review = self.reviews["projects"][0]["merge_requests"][0]["review"]
        review.update(roles=[dict(role="threads2", running=True)],
                      thread_checks=dict(state="running", verified=2, total=5,
                                         failures={"a": 3}, exhausted=["a"]))
        self.page.goto(URL + "#reviews")
        expect(self.find(".row .roles")).not_to_contain_text("/6")
        expect(self.find(".row .role.running")).to_have_count(1)
        expect(self.find(".row .roles")).not_to_contain_text("2/5")
        expect(self.find("#details")).to_contain_text("2/5")
        expect(self.find("#details")).to_contain_text("3 interruptions · no standalone retry")
        expect(self.find("#details")).not_to_contain_text("File interruptions")
        self.page.set_viewport_size(dict(width=375, height=740))
        expect(self.find(".ticket .signals")).to_contain_text("Threads")
        expect(self.find(".ticket .signals")).not_to_contain_text("2/5")
        expect(self.find(".ticket .signals")).not_to_contain_text("Failed")

    def test_review_details_show_failures_before_planning_a_new_revision(self):
        review = self.reviews["projects"][0]["merge_requests"][0]["review"]
        review.update(roles=[], file_interruptions=6,
                      thread_checks=dict(state=None, verified=0, total=0,
                                         failures={"a": 3}, exhausted=[]))
        self.page.goto(URL + "#reviews")
        expect(self.find("#details")).to_contain_text("6/6")
        expect(self.find("#details")).to_contain_text("3 interruptions")
        expect(self.find("#details")).not_to_contain_text("Threads verified")

    def test_review_queue_shows_one_thread_mark_and_keeps_replica_details(self):
        review = self.reviews["projects"][0]["merge_requests"][0]["review"]
        review.update(state="partial", file_interruptions=6, interruptions={"threads2": 3},
                      roles=[dict(role="threads1", complete=True),
                             dict(role="threads2", partial=True)],
                      thread_checks=dict(state="failed", verified=1, total=2,
                                         failures={"a": 3}, exhausted=["a"]))
        self.page.goto(URL + "#reviews")
        expect(self.find(".row .roles").locator("span.failed").first).to_have_text("6/6")
        expect(self.find(".row .slots").last.locator(".role")).to_have_count(1)
        expect(self.find(".row .role.failed")).to_have_attribute(
            "aria-label", "Threads · Automatic retries exhausted")
        expect(self.find(".row .roles")).not_to_contain_text("1/2")
        expect(self.find("#details")).to_contain_text("Threads1")
        expect(self.find("#details")).to_contain_text("Threads2")
        expect(self.find("#details")).to_contain_text("1/2")
        self.page.set_viewport_size(dict(width=375, height=740))
        expect(self.find(".ticket .signals")).to_contain_text("Failed 6/6")
        expect(self.find(".ticket .role.failed")).to_have_count(1)
        expect(self.find(".ticket .signals")).not_to_contain_text("1/2")

    def test_reviews_show_shared_worker_capacity(self):
        self.reviews.update(last_round=dict(id=7, status="PASS", created=60),
                            active_workers=3, limits=dict(total=8))
        self.page.goto(URL + "#reviews")
        expect(self.find("#context")).to_contain_text("Worker slots 3/8")

    def test_device_controls_on_first_status_error(self):
        self.changes = dict(access="desktop", error="Cannot read journal")
        self.page.goto(URL + "#phone")
        expect(self.find("#revoke")).to_be_visible()
        self.find("#done").click()
        expect(self.find("#pair")).to_be_visible()
        self.changes["access"] = "phone"
        self.page.reload()
        expect(self.find("#signout")).to_be_visible()

    def test_follow_waits_for_queue_unless_another_request_is_selected(self):
        for choose_other in (False, True):
            with self.subTest(choose_other=choose_other):
                projects = self.reviews["projects"]
                projects[1:] = [dict(name="new", errors=["no inventory"], merge_requests=[])]
                self.page.goto(URL)
                self.find("[data-follow=reviews]").click()
                expect(self.find("#alerts")).to_contain_text("new #1")
                expect(self.find("#alerts")).to_contain_text("Refresh")
                expect(self.find("#details")).to_be_hidden()
                if choose_other:
                    self.find(".row .title").click()
                else:
                    self.find("#search input").fill("#1")
                    expect(self.find(".row")).to_have_count(0)
                    self.page.keyboard.press("Enter")
                    self.page.keyboard.press("Escape")
                    expect(self.find(".row")).to_have_count(1)
                    expect(self.find("#alerts")).to_contain_text("new #1")
                    expect(self.find("#details")).to_be_hidden()
                projects[1] = project("new", request(1))
                self.find("#refresh").click()
                expect(self.find(".row")).to_have_count(2)
                title = "Request 2" if choose_other else "Request 1"
                expect(self.find("#details h2")).to_have_text(title)

    def test_follow_finds_a_completed_review_hidden_by_the_running_filter(self):
        projects = self.reviews["projects"]
        projects.append(project("new", error="no inventory"))
        self.page.goto(URL)
        self.find("[data-follow=reviews]").click()
        expect(self.find("#alerts")).to_contain_text("Try Refresh")
        self.find("[data-stage=running]").click()
        row = request(1)
        row["review"]["state"] = "complete"
        projects[1] = project("new", row)
        self.find("#refresh").click()
        expect(self.find("#alerts")).to_have_text("new #1 is hidden · Clear filters")
        expect(self.find("#details")).to_be_hidden()
        self.find('[data-filter=""]').click()
        expect(self.find("#alerts")).to_be_empty()
        expect(self.find("#details h2")).to_have_text("Request 1")

    def test_phone_poll_closes_a_ticket_that_left_the_filter(self):
        self.page.set_viewport_size(dict(width=390, height=800))
        row = request(1)
        self.reviews["projects"] = [project("app", row, request(2))]
        self.page.goto(URL + "#reviews")
        self.find("#refine").click()
        self.find("[data-stage=running]").click()
        self.page.wait_for_function("!history.state?.menu")
        self.find(".ticket .title").first.click()
        expect(self.find("#details h2")).to_have_text("Request 1")
        row["review"]["state"] = "complete"
        self.poll()
        expect(self.find(".ticket")).to_have_count(1)
        expect(self.find("#details")).to_be_hidden()
        self.page.wait_for_function("!history.state?.detail")

    def test_refresh_retries_locally_when_the_journal_is_busy(self):
        self.page.clock.install(time="2026-01-01T00:00:00Z")
        self.page.clock.pause_at("2026-01-01T00:01:00Z")
        for view, data, iid in (("changes", self.changes, 1), ("reviews", self.reviews, 2)):
            with self.subTest(view=view):
                self.mr_requests.clear()
                self.page.goto(URL + "#" + view)
                expect(self.find("#details h2")).to_have_text(f"Request {iid}")
                data["inventory_only"] = True
                self.find("#refresh").click()
                expect(self.find("#alerts")).to_contain_text("Showing status from")
                del data["inventory_only"]
                self.page.clock.run_for(800)
                expect(self.find("#alerts")).to_be_empty()
                expected = [("/" + view, method) for method in ("GET", "POST", "GET")]
                self.assertEqual(self.mr_requests, expected)

    def test_journal_delay_preserves_stage_only_for_unchanged_inventory(self):
        other = project("offline", error="missing checkout")
        self.reviews["projects"].append(other)
        self.page.goto(URL + "#reviews")
        self.find("[data-stage=running]").click()
        self.reviews["inventory_only"] = True
        del self.reviews["projects"][0]["merge_requests"][0]["review"]
        self.poll()
        expect(self.find("#alerts")).to_contain_text("Showing status from")
        expect(self.find("[data-stage=running]")).to_have_attribute("aria-pressed", "true")
        expect(self.find("#details")).to_contain_text("Running")
        other.update(project("offline", error="new error"))
        self.poll()
        expect(self.find("#alerts")).to_contain_text("new error")
        expect(self.find("#details")).not_to_contain_text("Running")

    def test_journal_delay_drops_review_when_inventory_advances(self):
        group = self.reviews["projects"][0]
        row = group["merge_requests"][0]
        self.page.goto(URL + "#reviews")
        expect(self.find("#details")).to_contain_text("Running")
        self.reviews["inventory_only"] = True
        group["updated_at"] += 1
        row["version"]["head"] = "d" * 40
        del row["review"]
        self.poll()
        expect(self.find("#details")).to_contain_text("d" * 10)
        expect(self.find("#details")).not_to_contain_text("Running")

    def test_draft_in_inventory_only_list(self):
        self.changes["inventory_only"] = True
        self.row.update(draft=True, title="Draft: Pending")
        del self.row["autofix"], self.row["review"]
        self.page.goto(URL)
        expect(self.find(".row .title")).to_have_text("Pending")
        expect(self.find(".row .draft")).to_have_text("Draft")

    def test_unverified_revision_keeps_the_pipeline_link(self):
        url = "https://example.org/pipelines/42"
        self.row.update(version=None, ci=dict(current=False, state="passed", url=url))
        self.page.goto(URL)
        for scope in (".row", "#details", ".ticket"):
            if scope == ".ticket":
                self.page.set_viewport_size(dict(width=390, height=800))
            link = self.find(f"{scope} a").filter(has=self.find(".ci"))
            expect(link).to_have_attribute("href", url)
            expect(link).to_have_attribute("title", "Head CI · unknown · revision unverified")
        self.find(".ticket .title").click()
        expect(self.find("#details .ci")).to_have_text("Unknown · revision unverified")

    def test_search_and_follow_reveal_a_child_in_a_collapsed_stack(self):
        child = request(2)
        child["version"] = dict(head="d" * 40, base="c" * 40)
        change = dict(child, parent=1, autofix={}, approval={}, rebase=dict(state="current"))
        self.changes["projects"] = [project("new", self.row, change)]
        self.reviews["projects"] = [project("new", child)]
        self.page.goto(URL)
        toggle = self.find("[data-stack]")
        selected = self.find(".row.selected .title")
        inspector = self.find("#details h2")
        expect(toggle).to_have_attribute("aria-expanded", "false")
        expect(self.find(".row .title")).to_have_text("Request 1")
        search = self.find("#search input")
        search.fill(child["version"]["base"])
        expect(selected).to_be_visible()
        expect(selected).to_have_text("Request 2")
        expect(inspector).to_have_text("Request 2")

        search.fill("")
        expect(toggle).to_have_attribute("aria-expanded", "false")
        expect(self.find(".row .title")).to_have_text("Request 1")
        self.find("#sidebar [data-view=reviews]").click()
        self.find("[data-follow=changes]").click()
        expect(toggle).to_have_attribute("aria-expanded", "true")
        expect(selected).to_be_visible()
        expect(selected).to_have_text("Request 2")
        expect(inspector).to_have_text("Request 2")

    def test_search_by_base_in_both_queues(self):
        for view, iid in (("changes", 1), ("reviews", 2)):
            self.page.goto(URL + "#" + view)
            title = self.find(".row .title")
            expect(title).to_have_text(f"Request {iid}")
            search = self.find("#search input")
            search.fill("missing")
            expect(title).to_have_count(0)
            for length in (10, 40):
                search.fill("b" * length)
                expect(title).to_have_text(f"Request {iid}")

    def test_unknown_ci_and_published_head_search(self):
        self.row["published_head"] = "c" * 40
        self.page.goto(URL)
        self.find("#search input").fill(self.row["published_head"])
        expect(self.find(".row .ci")).to_have_attribute("title", "Head CI · unknown")
        expect(self.find("#details .ci")).to_have_text("Unknown")
        self.find("#search input").fill("")
        self.page.set_viewport_size(dict(width=390, height=800))
        expect(self.find(".ticket .ci")).to_be_visible()
        del self.row["published_head"]
        self.row["version"] = None
        self.poll()
        self.find(".ticket .title").click()
        expect(self.find("#details")).to_contain_text("Revision unavailable")
        expect(self.find("#details .ci")).to_have_text("Unknown")
        self.row["version"] = request(1)["version"]
        self.poll()
        expect(self.find("#details .pair").filter(has_text="Head CI")).to_contain_text("—")
        expect(self.find(".ticket .ci")).to_have_count(0)


if __name__ == "__main__":
    if "--webkit" in sys.argv:
        sys.argv.remove("--webkit")
        BrowserTest.webkit = True
    unittest.main()
