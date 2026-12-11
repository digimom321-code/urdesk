import re


def page_signals(html: str) -> dict:
    out: dict = {}
    if not html:
        return out
    sitekeys = []
    m = re.findall(r'data-sitekey="([^"]+)"', html)
    sitekeys.extend(m)
    m = re.findall(r"data-sitekey='([^']+)'", html)
    sitekeys.extend(m)
    m = re.findall(r"sitekey\s*[:=]\s*[\"']([0-9A-Za-z_-]{16,})", html)
    sitekeys.extend(m)
    if sitekeys:
        out["sitekey"] = sitekeys[0]
    if "turnstile" in html.lower():
        out["kind"] = "turnstile"
    elif "hcaptcha" in html.lower():
        out["kind"] = "hcaptcha"
    else:
        out["kind"] = "recaptcha-v2"
    return out
