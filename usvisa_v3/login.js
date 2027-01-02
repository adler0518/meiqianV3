// 登录页只读检查与单次动作脚本（固定 2 参：action, data）。不包含任何等待/轮询/自动验证处理。
const [action, data] = arguments;
return (() => {
  const allowedHosts = ["www.usvisascheduling.com", "usvisascheduling.com", "atlasauth.b2clogin.com"];
  const httpsOk = location.protocol === "https:" && allowedHosts.includes(location.hostname);
  const testOk = Boolean(data && data.test_origin === location.origin && location.hostname === "127.0.0.1");
  if (!(httpsOk || testOk)) return { kind: "outside" };
  const d = data || {};
  const host = location.hostname;
  const path = location.pathname.toLowerCase();
  const loginHost = host === "atlasauth.b2clogin.com";
  const clean = s => String(s == null ? "" : s).trim().replace(/\s+/g, " ");
  const norm = s => clean(s).toUpperCase();
  const nodes = sel => Array.from(document.querySelectorAll(sel));
  const get = id => document.getElementById(id);
  const visible = el => {
    if (!el || !el.getClientRects().length) return false;
    if (el.closest("[hidden],[inert],[aria-hidden=true]")) return false;
    const st = getComputedStyle(el);
    return st.visibility === "visible" && st.opacity !== "0";
  };
  const usable = el => Boolean(visible(el) && !el.matches(":disabled,[readonly],[aria-disabled=true]") &&
    getComputedStyle(el).pointerEvents !== "none");
  const body = (document.body && document.body.innerText) || "";
  const title = clean((document.querySelector("main h1, h1") && document.querySelector("main h1, h1").innerText) || document.title);
  const pageText = (document.title + "\n" + title + "\n" + body).toLowerCase();
  const navStatus = (performance.getEntriesByType("navigation")[0] && performance.getEntriesByType("navigation")[0].responseStatus) || 0;

  const BLOCK_RE = /error\s*1015|access denied|访问被拒绝|rate limit|请求过于频繁|too many requests|error\s*1020|\b1020\b/i;
  const CHALLENGE_RE = /请稍候|just a moment|安全验证|verify you are human|verifying you are human|checking your browser|确认您是真人|验证您是真人/i;
  const challengeMarkup = Boolean(document.querySelector("#challenge-running, #cf-challenge-running, #challenge-stage")) ||
    nodes('iframe[src*="challenges.cloudflare.com"]').some(visible);
  const challengeHit = CHALLENGE_RE.test(pageText) || challengeMarkup;
  // Cloudflare 挑战页的导航响应常为 403：挑战信号优先于 HTTP 状态码，避免把挑战页误判为 blocked
  const blocked = BLOCK_RE.test(pageText) || (!challengeHit && (navStatus === 401 || navStatus === 403 || navStatus === 429));

  const captchaInput = nodes("input").filter(el => visible(el) &&
    /captcha|验证码/i.test([el.id || "", el.name || "", el.placeholder || ""].join(" ")));
  const captchaImg = nodes("img").filter(el => visible(el) &&
    /captcha/i.test([el.id || "", el.src || "", el.alt || "", el.className && String(el.className) || ""].join(" ")));
  const badImage = nodes("img").filter(el => visible(el) && /^data:image/i.test(el.src || "") &&
    /captcha/i.test([el.id || "", el.alt || "", el.className && String(el.className) || ""].join(" ")));
  const captcha = {
    present: captchaInput.length > 0 || captchaImg.length > 0 || badImage.length > 0,
    input_found: captchaInput.length > 0,
    img_found: captchaImg.length > 0 || badImage.length > 0
  };

  const otpHintSelectors = Array.isArray(d.otp_hints) ? d.otp_hints.filter(x => typeof x === "string" && x) : [];
  const otpByHint = otpHintSelectors.some(sel => { try { return nodes(sel).some(visible); } catch (e) { return false; } });
  const otpInputs = nodes("input").filter(el => visible(el) && (
    /^(email_ver_input|otc|otp|verificationcode)$/i.test(el.id || "") ||
    /^(email_ver_input|otc|otp|verificationcode)$/i.test(el.name || "") ||
    /email_ver_input|verificationcode/i.test([el.id || "", el.name || ""].join(" "))));
  const kbaPromptsAll = nodes("p[id^=kbq]").filter(visible);
  const kbaResponsesAll = nodes('input[id^="kba"][id$="_response"]').filter(visible);
  const passwordVisible = Boolean(get("password") && visible(get("password")));
  const otpText = /输入验证码|verification code|we've sent a code|we’ve sent a code|已发送验证码/i.test(body);
  const otp = {
    present: otpByHint || otpInputs.length > 0 || (otpText && !passwordVisible && kbaResponsesAll.length === 0),
    evidence: otpByHint ? "hint" : (otpInputs.length ? "input" : (otpText && !passwordVisible && kbaResponsesAll.length === 0 ? "text" : ""))
  };

  const kba = kbaPromptsAll.map(p => {
    const m = (p.id || "").match(/^kbq(\d+)/);
    const n = m ? m[1] : "";
    const input = get("kba" + n + "_response");
    return { n: n, q: clean(p.innerText), has_value: Boolean(input && clean(input.value)) };
  });

  const termsSelectors = ["#terms-conditions-confirmation", "#confidentiality-agreement"];
  const termsBoxes = termsSelectors.map(sel => {
    const el = document.querySelector(sel);
    return { selector: sel, checked: Boolean(el && el.checked) };
  });
  const termsSubmit = get("submit-agreement");
  const terms = {
    checkboxes: termsBoxes,
    checked_count: termsBoxes.filter(x => x.checked).length,
    submit: "#submit-agreement",
    submit_present: Boolean(termsSubmit),
    submit_enabled: usable(termsSubmit)
  };

  const user = get("signInName");
  const password = get("password");
  const submit = document.querySelector("button#continue,input#continue[type=submit],input#continue[type=button]");
  const busy = nodes("[aria-busy=true],[role=progressbar]").some(visible);
  const formReady = Boolean(document.readyState !== "loading" && usable(user) && usable(password) && usable(submit) &&
    !(get("newPassword") && visible(get("newPassword"))) && !busy &&
    user.form && password.form && user.form === password.form && (!submit.form || submit.form === user.form));

  const errorContainers = nodes(".validation-summary-errors,.atlas_validationalert,.alert-danger,[role=alert]")
    .filter(el => visible(el) && clean(el.innerText));
  const errorText = errorContainers.map(el => clean(el.innerText)).join(" ");
  let errorKind = "";
  if (errorText) {
    if (/captcha|验证码/i.test(errorText)) errorKind = "captcha";
    else if (/password|username|credentials|account|invalid|incorrect|密码|用户名|账户|不正确|错误/i.test(errorText)) errorKind = "credentials";
    else errorKind = "other";
  }
  const kbaError = Boolean(errorText) && /did not match|do not match|不匹配|答案/i.test(errorText) &&
    (kba.length > 0 || /security|安全问题/i.test(path + " " + title));

  function authPositive() {
    const hrefSignal = nodes("a[href]").some(a => a.origin === location.origin && (
      /\/signout(?:[/?#]|$)/i.test(a.pathname || "") ||
      /\/logout(?:[/?#]|$)/i.test(a.pathname || "") ||
      (visible(a) && (
        /\/applicant_details\/application_details/i.test(a.pathname || "") ||
        /\/schedule\/?$/i.test(a.pathname || "") ||
        /\/manage_applications/i.test(a.pathname || "") ||
        /\/applicant_home/i.test(a.pathname || "")
      ))
    ));
    const dropdown = nodes("a.dropdown-toggle[title]").some(a => visible(a) && clean(a.innerText));
    return hrefSignal || dropdown;
  }
  const loginInputsVisible = Boolean((user && visible(user)) || (password && visible(password)));
  const isSignInPath = /\/signin\/?$/i.test(path);
  const auth = !loginHost && !isSignInPath && !loginInputsVisible && authPositive();
  const landingText = /开始申请|继续申请|continue application|start application/i.test(body);
  const isLanding = !loginHost && /^\/(zh-cn|en-us)\/?$/i.test(path) && landingText && !auth;

  let kind = "unknown";
  if (blocked) kind = "blocked";
  else if (challengeHit) kind = "cf_challenge";
  else if (/changepassword|resetpassword/i.test(location.href || "") || (get("newPassword") && visible(get("newPassword")))) kind = "password_change";
  else if (captcha.present) kind = "atlas_captcha";
  else if (otp.present) kind = "email_otp";
  else if (kba.length > 0) kind = "kba";
  else if (/termsandconditions/i.test(path) && termsSubmit && visible(termsSubmit)) kind = "terms";
  else if (formReady && !captcha.present && !otp.present) kind = "login_form";
  else if (auth && /\/schedule\/?$/i.test(path)) kind = "schedule";
  else if (auth) kind = "home";
  else if (isLanding) kind = "login_landing";
  else if (document.readyState === "loading" || !clean(body)) kind = "loading";

  const result = {
    kind: kind, url: location.href, title: title,
    login_form_ready: formReady,
    prefilled: {
      username_nonempty: Boolean(user && clean(user.value)),
      password_nonempty: Boolean(password && clean(password.value))
    },
    captcha: captcha,
    otp: { present: otp.present, evidence: otp.evidence },
    kba: kba,
    terms: terms,
    kba_error: kbaError,
    error_kind: errorKind,
    blocked: kind === "blocked",
    authenticated: Boolean(auth)
  };

  if (action === "inspect" || action === "inspect_terms") return result;

  function setValue(el, value) {
    if (!el) return false;
    try {
      const proto = el.tagName === "TEXTAREA" ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
      const desc = Object.getOwnPropertyDescriptor(proto, "value");
      if (desc && desc.set) desc.set.call(el, value); else el.value = value;
    } catch (e) { el.value = value; }
    for (const name of ["input", "change", "blur"]) {
      el.dispatchEvent(new Event(name, { bubbles: true }));
    }
    return el.value === value;
  }

  if (action === "fill_credentials") {
    const wantedUser = typeof d.username === "string" ? d.username : "";
    const wantedPass = typeof d.password === "string" ? d.password : "";
    if (!wantedUser || !wantedPass) return { kind: "changed" };
    const u = get("signInName");
    const p = get("password");
    if (!u || !p || !visible(u) || !visible(p)) return { kind: "changed" };
    if ((u.value && u.value !== wantedUser) || (p.value && p.value !== wantedPass)) {
      return { kind: "mismatch" };
    }
    if (!u.value && !setValue(u, wantedUser)) return { kind: "changed" };
    if (!p.value && !setValue(p, wantedPass)) return { kind: "changed" };
    const post = classifyAgain();
    if (post.kind === "cf_challenge") return { kind: "manual_needed", reason: "challenge" };
    if (post.kind === "atlas_captcha" || post.captcha.present) return { kind: "manual_needed", reason: "captcha" };
    if (post.kind === "email_otp" || post.otp.present) return { kind: "manual_needed", reason: "otp" };
    if (post.kind !== "login_form") return { kind: "changed" };
    const btn = document.querySelector("button#continue,input#continue[type=submit],input#continue[type=button]");
    if (!usable(btn)) return { kind: "changed" };
    btn.click();
    return { kind: "clicked" };
  }

  if (action === "submit_kba") {
    const answers = Array.isArray(d.answers) ? d.answers : [];
    const prompts = nodes("p[id^=kbq]").filter(visible).map(p => {
      const m = (p.id || "").match(/^kbq(\d+)/);
      return { n: m ? m[1] : "", q: clean(p.innerText) };
    });
    if (!prompts.length) return { kind: "changed" };
    const expected = new Map();
    for (const row of answers) {
      if (!row || row.n === undefined || row.n === null || typeof row.answer !== "string") return { kind: "changed" };
      const key = String(row.n).trim();
      if (!key || expected.has(key)) return { kind: "changed" };
      expected.set(key, row.answer);
    }
    const pageNums = prompts.map(p => p.n).sort();
    const answerNums = Array.from(expected.keys()).sort();
    if (pageNums.length !== answerNums.length || pageNums.some((n, i) => n !== answerNums[i])) {
      return { kind: "changed" };
    }
    const controls = prompts.map(p => ({ n: p.n, input: get("kba" + p.n + "_response"), wanted: expected.get(p.n) }));
    if (controls.some(c => !c.input || !usable(c.input))) return { kind: "changed" };
    for (const c of controls) {
      const existing = clean(c.input.value);
      const wanted = clean(c.wanted);
      if (existing && existing !== wanted) return { kind: "mismatch" };
    }
    for (const c of controls) {
      const wanted = clean(c.wanted);
      if (!wanted) return { kind: "changed" };
      if (clean(c.input.value) !== wanted && !setValue(c.input, wanted)) return { kind: "changed" };
    }
    const btn = document.querySelector("button#continue,input#continue[type=submit],input#continue[type=button]");
    if (!usable(btn)) return { kind: "changed" };
    btn.click();
    return { kind: "clicked" };
  }

  return { kind: "unsupported_action" };

  // 填写后重新同步分类，不复用旧 DOM 结果（不发起任何网络请求/长等待）
  function classifyAgain() {
    const nowText = (document.title + "\n" + ((document.body && document.body.innerText) || "")).toLowerCase();
    const nowChallenge = CHALLENGE_RE.test(nowText) ||
      Boolean(document.querySelector("#challenge-running, #cf-challenge-running, #challenge-stage")) ||
      nodes('iframe[src*="challenges.cloudflare.com"]').some(visible);
    const nowBlocked = BLOCK_RE.test(nowText) || (!nowChallenge && (navStatus === 401 || navStatus === 403 || navStatus === 429));
    const capIn = nodes("input").filter(el => visible(el) &&
      /captcha|验证码/i.test([el.id || "", el.name || "", el.placeholder || ""].join(" ")));
    const capImg = nodes("img").filter(el => visible(el) &&
      (/captcha/i.test([el.id || "", el.src || "", el.alt || "", el.className && String(el.className) || ""].join(" ")) ||
       (/^data:image/i.test(el.src || "") && /captcha/i.test([el.id || "", el.alt || "", el.className && String(el.className) || ""].join(" ")))));
    const nowOtp = otpHintSelectors.some(sel => { try { return nodes(sel).some(visible); } catch (e) { return false; } }) ||
      nodes("input").filter(el => visible(el) &&
        /email_ver_input|verificationcode/i.test([el.id || "", el.name || ""].join(" "))).length > 0;
    const u = get("signInName"), p = get("password");
    const btn = document.querySelector("button#continue,input#continue[type=submit],input#continue[type=button]");
    const nowBusy = nodes("[aria-busy=true],[role=progressbar]").some(visible);
    const nowReady = Boolean(document.readyState !== "loading" && usable(u) && usable(p) && usable(btn) && !nowBusy &&
      u.form && p.form && u.form === p.form && (!btn.form || btn.form === u.form));
    return {
      kind: nowBlocked ? "blocked" : (nowChallenge ? "cf_challenge" : ((capIn.length || capImg.length) ? "atlas_captcha" :
        (nowOtp ? "email_otp" : (nowReady ? "login_form" : "changed")))),
      captcha: { present: capIn.length > 0 || capImg.length > 0 },
      otp: { present: nowOtp }
    };
  }
})()
