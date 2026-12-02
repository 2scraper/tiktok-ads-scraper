"""Temporary measurement (not for merging): after the 3D captcha is solved,
does the scraper's OWN search request return ads, or only the page's shape?

Opens the full-query library URL, converts the challenge image to PNG inside
the page (fetch + canvas, no Pillow), solves it with CoordinatesTask (at most
MAX_SOLVES paid tasks), re-opens the URL, then posts four variants with the
page's fresh x-ccl-str and prints status / length / gate / total for each.
TWOCAPTCHA_KEY comes from the environment and is never printed.
"""
import base64, json, os, sys, time, urllib.request
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import product_parser as P
from playwright.sync_api import sync_playwright

KEY = os.environ.get("TWOCAPTCHA_KEY", "")
MAX_SOLVES = int(os.environ.get("MAX_SOLVES", "3"))
API = "https://api.2captcha.com"

PNG_JS = """async () => {
  const el = document.querySelector('#captcha-verify-image');
  if (!el) return null;
  const r = el.getBoundingClientRect();
  const res = await fetch(el.src); const blob = await res.blob();
  const bm = await createImageBitmap(blob);
  const c = document.createElement('canvas'); c.width = bm.width; c.height = bm.height;
  c.getContext('2d').drawImage(bm, 0, 0);
  return {png: c.toDataURL('image/png'), w: bm.width, h: bm.height,
          box: {x: r.x, y: r.y, width: r.width, height: r.height}, src: el.src};
}"""


def api(method, payload):
    req = urllib.request.Request(f"{API}/{method}", data=json.dumps(payload).encode(),
                                 headers={"content-type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())


def solve(png, comment):
    created = api("createTask", {"clientKey": KEY, "task": {
        "type": "CoordinatesTask", "body": base64.b64encode(png).decode(),
        "comment": comment, "minClicks": 2, "maxClicks": 2}})
    if created.get("errorId"):
        return None, None, f"createTask refused: {created.get('errorCode')}"
    task = created["taskId"]
    t0 = time.time()
    while time.time() - t0 < 150:
        time.sleep(5)
        res = api("getTaskResult", {"clientKey": KEY, "taskId": task})
        if res.get("errorId"):
            return task, None, f"getTaskResult: {res.get('errorCode')}"
        if res.get("status") == "ready":
            return task, res["solution"].get("coordinates") or [], f"cost {res.get('cost')}, {round(time.time() - t0)} s"
    return task, None, "timed out"


def summary(status, body, headers):
    gate = (headers or {}).get("bdturing-verify", "")
    out = {"status": status, "len": len(body), "gate": "3d" if '"3d"' in gate else ("yes" if gate else "")}
    try:
        d = json.loads(body)
        out.update(code=d.get("code"), total=d.get("total"), has_more=d.get("has_more"),
                   n=len(d.get("data") or []), search_id=bool(d.get("search_id")))
        out["_sid"] = d.get("search_id")
    except Exception:  # noqa: BLE001
        pass
    return out


def main():
    if not KEY:
        print("measure: no TWOCAPTCHA_KEY"); return 1
    now = int(time.time())
    start = now - 30 * 86400
    url = P.UI_URL + (f"?region=DE&start_time={start * 1000}&end_time={now * 1000}"
                      "&adv_name=&adv_biz_ids=&query_type=&sort_type=last_shown_date,desc")
    seen = []
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        ctx = browser.new_context(viewport={"width": 1366, "height": 900}, locale="en-US")
        page = ctx.new_page()

        def on_resp(r):
            if "/api/v1/search" in r.url:
                try:
                    body = r.body()
                except Exception:  # noqa: BLE001
                    body = b""
                seen.append({"url": r.url, "req_headers": r.request.headers,
                             "post": r.request.post_data, **summary(r.status, body, r.headers)})
        page.on("response", on_resp)
        page.goto(url, wait_until="domcontentloaded", timeout=60000)
        img = page.locator("#captcha-verify-image")
        try:
            img.wait_for(state="visible", timeout=25000)
        except Exception:  # noqa: BLE001
            print("measure: no captcha appeared; search answers:",
                  [{k: v for k, v in s.items() if k in ("status", "len", "gate")} for s in seen])
        page.wait_for_timeout(1500)
        solved = not img.is_visible()
        for attempt in range(1, MAX_SOLVES + 1):
            if solved:
                break
            shot = page.evaluate(PNG_JS)
            png = base64.b64decode(shot["png"].split(",", 1)[1])
            print(f"measure: in-page PNG {len(png)} bytes, {shot['w']}x{shot['h']}, shown {round(shot['box']['width'])}x{round(shot['box']['height'])}")
            prompt = page.evaluate("""() => { const e=[...document.querySelectorAll('div,span,p')]
                .map(x=>x.innerText||'').find(t=>/Select .* objects/i.test(t) && t.length<80);
                return e ? e.split('\\n')[0] : null; }""") or "Select 2 objects that are the same shape"
            comment = prompt.rstrip(":") + ". Click the two objects that have the same 3D shape (letters, digits and shapes count as objects)."
            task, points, note = solve(png, comment)
            print(f"measure attempt {attempt}: {note}; points {points}")
            if not points:
                break
            box = shot["box"]
            for p in points:
                page.mouse.click(box["x"] + p["x"] * box["width"] / shot["w"],
                                 box["y"] + p["y"] * box["height"] / shot["h"])
                page.wait_for_timeout(600)
            page.get_by_text("Confirm", exact=True).last.click(timeout=5000)
            page.wait_for_timeout(8000)
            if img.is_visible():
                api("reportIncorrect", {"clientKey": KEY, "taskId": task})
                print(f"measure attempt {attempt}: refused; reported incorrect")
                page.wait_for_timeout(1500)
            else:
                solved = True
                print(f"measure attempt {attempt}: accepted")
        if not solved:
            print("measure: not solved"); browser.close(); return 1
        n = len(seen)
        page.goto(url, wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(12000)
        again = seen[n:]
        print("measure: page's own search after re-open:",
              [{k: v for k, v in s.items() if k in ("status", "len", "gate", "total", "n")} for s in again])
        ok = [s for s in again if s.get("req_headers", {}).get("x-ccl-str")]
        if not ok:
            print("measure: no token after re-open"); browser.close(); return 1
        tok = ok[-1]["req_headers"]["x-ccl-str"]
        page_url, page_post = ok[-1]["url"], ok[-1]["post"]
        hdr = {"content-type": "application/json", "accept": "application/json, text/plain, */*",
               "referer": P.UI_URL, "x-ccl-str": tok}
        e = int(time.time()); s = e - 30 * 86400

        def post(label, u, body):
            r = ctx.request.post(u, headers=hdr, data=body)
            out = summary(r.status, r.body(), r.headers)
            print(f"measure {label}: " + json.dumps({k: v for k, v in out.items() if k != "_sid"}))
            return out

        old_url = P.search_url("DE", s, e, 1)
        pb = json.loads(page_post)
        b = post("B page URL+body", page_url, pb)
        post("B again (same token reused)", page_url, pb)
        if b.get("_sid"):
            post("B2 page URL + page body with search_id (page 2)", page_url, dict(pb, search_id=b["_sid"]))
        post("D page URL + old body", page_url, P.search_body(""))
        post("E old URL + page body", old_url, pb)
        post("F page URL + page body, query nike type 1", page_url, dict(pb, query="nike", query_type="1"))
        from urllib.parse import urlsplit, parse_qsl, urlencode
        q = dict(parse_qsl(urlsplit(page_url).query))
        print("measure: page URL params:", sorted(q))
        minimal = "https://library.tiktok.com/api/v1/search?" + urlencode({k: q[k] for k in ("region", "type", "start_time", "end_time") if k in q})
        post("G minimal params (page times) + page body", minimal, pb)
        post("H minimal params + aid/app_name + page body", minimal + "&aid=" + q.get("aid", "") + "&app_name=" + q.get("app_name", ""), pb)
        r = page.evaluate("""async (spec) => { const res = await fetch(spec.url, {method:'POST', headers: spec.h, body: spec.b, credentials:'include'});
              const t = await res.text(); return {status: res.status, len: t.length, gate: res.headers.get('bdturing-verify') ? 'yes' : '', head: t.slice(0, 60)}; }""",
                          {"url": page_url, "h": hdr, "b": page_post})
        print("measure I page URL+body (in-page fetch): " + json.dumps(r))
        browser.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
