"use strict";
/**
 * browser-policy.test.js — the embedded browser's decisions, tested where they are made.
 *
 * These are the requirements a Linux CI runner can check without Electron: which schemes a
 * page may reach, what a typed address means, that every permission is refused, that the
 * certificate verdict leaves Chromium's own check in place, that a download is never given a
 * path of its own, and where the view's box comes from.
 */

const { test } = require("node:test");
const assert = require("node:assert");

const {
  BROWSER_PARTITION,
  addressTarget,
  annotationAllowed,
  blocksMainFrameNavigation,
  browserNavPolicy,
  browserRect,
  certificateResult,
  mimeTypeFor,
  newWindowTarget,
  parseRemoteUrl,
  remoteUrlOf,
  pageStillCurrent,
  permissionGranted,
  saveDialogOptions,
} = require("../browser-policy");

test("the browser has a partition of its own, and it is persisted", () => {
  assert.strictEqual(BROWSER_PARTITION, "persist:emrg-browser");
  // The prefix is the whole mechanism: without it the partition is in-memory and a sign-in
  // does not survive the restart that requirement 5 is about.
  assert.match(BROWSER_PARTITION, /^persist:/, "a non-persisted partition forgets its cookies on quit");
});

test("a page may navigate to http, https, file and about, and nothing else", () => {
  for (const url of [
    "https://example.com/",
    "http://localhost:3000/index.html",
    "file:///Users/someone/page.html",
    "about:blank",
  ]) {
    assert.strictEqual(browserNavPolicy(url), "allow", `${url} is a page this browser draws`);
  }
  for (const url of [
    "javascript:alert(1)",
    "data:text/html,<h1>x</h1>",
    "blob:https://example.com/1234",
    "chrome://settings",
    "mailto:someone@example.com",
    "view-source:https://example.com/",
    "",
  ]) {
    assert.strictEqual(browserNavPolicy(url), "deny", `${url} is not a navigation the view may make`);
  }
  // A subject that is not a string is a refusal, not a crash: this runs inside an event
  // handler, where a throw leaves the navigation to proceed.
  assert.strictEqual(browserNavPolicy(null), "deny");
  assert.strictEqual(browserNavPolicy(undefined), "deny");
});

test("a new window becomes a navigation in the same view, or is refused", () => {
  assert.strictEqual(newWindowTarget("https://example.com/two"), "https://example.com/two");
  assert.strictEqual(newWindowTarget("file:///tmp/a.html"), "file:///tmp/a.html");
  // Refusing outright is the safe half: a window this app opened would carry no policy.
  assert.strictEqual(newWindowTarget("mailto:someone@example.com"), null);
  assert.strictEqual(newWindowTarget("javascript:alert(1)"), null);
  assert.strictEqual(newWindowTarget(null), null);
});

test("a typed address is read as an address, not as a string to be parsed", () => {
  const url = (raw) => addressTarget(raw);

  assert.deepStrictEqual(url("https://example.com/a?b=1"), { ok: true, url: "https://example.com/a?b=1" });
  // The three shapes people actually type. `example.com` throws in `new URL`, and
  // `localhost:3000` parses as a `localhost:` protocol, so both need reading.
  assert.deepStrictEqual(url("example.com"), { ok: true, url: "https://example.com" });
  assert.deepStrictEqual(url("localhost:3000"), { ok: true, url: "http://localhost:3000" });
  assert.deepStrictEqual(url("127.0.0.1:8080/a"), { ok: true, url: "http://127.0.0.1:8080/a" });
  // A host that is not this machine gets https even with a port on it.
  assert.deepStrictEqual(url("example.com:8443/x"), { ok: true, url: "https://example.com:8443/x" });
  // Surrounding space is the paste's, not the address's.
  assert.deepStrictEqual(url("  example.com  "), { ok: true, url: "https://example.com" });

  assert.deepStrictEqual(url(""), { ok: false, error: "empty" });
  assert.deepStrictEqual(url("   "), { ok: false, error: "empty" });
  assert.deepStrictEqual(url(null), { ok: false, error: "empty" });
  // A scheme the browser cannot render is refused rather than repaired into a URL.
  assert.deepStrictEqual(url("javascript:alert(1)"), { ok: false, error: "scheme" });
  assert.deepStrictEqual(url("data:text/html,x"), { ok: false, error: "scheme" });
  // A scheme with no host is an error page nobody asked for.
  assert.deepStrictEqual(url("http://"), { ok: false, error: "invalid" });

  // A path on this machine is a file, not a host (issue #3229). Before this branch existed,
  // `/Users/me/a.html` carried no scheme, its first `[/?#]`-separated segment was empty, and
  // the built address was `https:///Users/me/a.html` — which Chromium parses with host `users`
  // and then really navigates to, so the view went blank and the bar said nothing.
  assert.deepStrictEqual(url("/Users/me/report.html"), {
    ok: true,
    url: "file:///Users/me/report.html",
  });
  // A path may hold a space or a CJK name; the address carries them percent-encoded.
  assert.deepStrictEqual(url("  /tmp/a b.html  "), { ok: true, url: "file:///tmp/a%20b.html" });
  assert.deepStrictEqual(url("/tmp/中文.html"), {
    ok: true,
    url: "file:///tmp/%E4%B8%AD%E6%96%87.html",
  });
  // A Windows drive is a path, not the one-letter scheme its colon makes it look like.
  assert.deepStrictEqual(url("C:\\Users\\me\\a.html"), {
    ok: true,
    url: "file:///C:/Users/me/a.html",
  });
  // Text whose first segment is empty names no host. It is refused where the bar can say so,
  // rather than navigated to and lost — the protocol-relative spelling included.
  assert.deepStrictEqual(url("///"), { ok: false, error: "invalid" });
  assert.deepStrictEqual(url("//example.com/x"), { ok: false, error: "invalid" });
});

test("a local path keeps the characters the URL syntax would otherwise eat", () => {
  // The criterion is a round trip: the address the bar builds has to name the file that was
  // typed. `#`, `?` and a bare `%` are URL syntax inside a path, and all three fail silently —
  // `file:///tmp/re#1.html` is the address of a file called `re`, so the bar answered "ok" and
  // the panel loaded a different file from the one the host asked for.
  //
  // The round trip is read off the address's own path, never through `fileURLToPath`: that one
  // answers in the host's separators and, on Windows, resolves `/tmp/x` against the working
  // directory's drive — so the same typed text would be judged by a different rule per platform,
  // and a Windows-only red would say nothing about the characters this test is about.
  // `a\b.html` is the separator's case, not the syntax's: on this host a backslash is an ordinary
  // character in a name, so rewriting it as `/` addressed `/tmp/a/b.html` — a file in a directory
  // that was never named, with the bar reporting success.
  for (const name of [
    "report.html",
    "re#1.html",
    "a?b.html",
    "100%.html",
    "a b.html",
    "中文.html",
    "a\\b.html",
  ]) {
    const typed = `/tmp/${name}`;
    const parsed = addressTarget(typed);
    assert.strictEqual(parsed.ok, true, `${typed} is a path on this machine and has to be accepted`);
    assert.strictEqual(
      decodeURIComponent(new URL(parsed.url).pathname),
      typed,
      `${typed} must come back as itself, not as a name the URL syntax cut short`,
    );
  }
  // The address is spelled the same on every host: no drive is invented for a path typed with a
  // leading `/`, which is what `pathToFileURL` adds on Windows.
  assert.deepStrictEqual(addressTarget("/tmp/re#1.html"), {
    ok: true,
    url: "file:///tmp/re%231.html",
  });
  // The drive shape stays what the test above pins, and its `%` is escaped too.
  assert.deepStrictEqual(addressTarget("C:\\Users\\me\\100%.html"), {
    ok: true,
    url: "file:///C:/Users/me/100%25.html",
  });
});

test("every permission is refused, the five named ones included", () => {
  // The names are Electron's own permission strings; the last two stand for a permission
  // this build has never heard of, which must get the same answer as the ones it has.
  for (const permission of [
    "media",
    "notifications",
    "geolocation",
    "clipboard-read",
    "clipboard-sanitized-write",
    "display-capture",
    "midi",
    "fullscreen",
    "some-future-permission",
    "unknown",
  ]) {
    assert.strictEqual(permissionGranted(permission), false, `${permission} must not be granted`);
  }
});

test("a certificate error is left to Chromium, not accepted and not blanket-rejected", () => {
  // 0 accepts every certificate (a self-signed one included) and -2 rejects every certificate
  // (a valid one included). -3 asks Chromium for its own verdict, which is the only answer
  // that lets a valid site load and still fails an invalid certificate.
  assert.strictEqual(certificateResult(), -3);
  assert.notStrictEqual(certificateResult(), 0);
  assert.notStrictEqual(certificateResult(), -2);
});

test("a download's dialog is pre-filled with the file's name and with no directory", () => {
  assert.deepStrictEqual(saveDialogOptions("report.zip"), { defaultPath: "report.zip" });
  // The name comes from the response's Content-Disposition, so the page, not the person
  // clicking Save, chose it: the last segment is the only part that can be a file's own name.
  assert.deepStrictEqual(saveDialogOptions("../../evil.sh"), { defaultPath: "evil.sh" });
  assert.deepStrictEqual(saveDialogOptions("dir/name.txt"), { defaultPath: "name.txt" });
  assert.deepStrictEqual(saveDialogOptions("/etc/passwd"), { defaultPath: "passwd" });
  assert.deepStrictEqual(saveDialogOptions("a\\..\\b.txt"), { defaultPath: "b.txt" });
  // No file name holds a control character, and a newline is how one name becomes two.
  assert.deepStrictEqual(saveDialogOptions("x\ny"), { defaultPath: "xy" });
  assert.deepStrictEqual(saveDialogOptions("a\u0000b.zip"), { defaultPath: "ab.zip" });
  assert.deepStrictEqual(saveDialogOptions("trailing\u007f.zip"), { defaultPath: "trailing.zip" });
  // Nothing left to name → nothing pre-filled; the dialog is still the dialog's to ask.
  for (const nothing of ["", "   ", "..", ".", "...", "/", "\\", "//", undefined, null, 42, {}]) {
    assert.deepStrictEqual(saveDialogOptions(nothing), {}, `${JSON.stringify(nothing)} pre-filled a path`);
  }
  // The ordinary name must survive all of the above: a fix that strips everything fails here.
  assert.deepStrictEqual(Object.keys(saveDialogOptions("a.zip")), ["defaultPath"]);
  assert.doesNotMatch(JSON.stringify(saveDialogOptions("../../evil.sh")), /[\\/]/, "a path would choose for the user");
});

test("the view's box comes from the renderer's measurement, rounded", () => {
  assert.deepStrictEqual(
    browserRect({ x: 10.4, y: 20.6, width: 300.5, height: 400.4 }),
    { x: 10, y: 21, width: 301, height: 400 },
  );
  // A collapsed column measures zero, and that is an instruction to hide rather than a box
  // to set: a view of size 0 still takes part in layout.
  assert.strictEqual(browserRect({ x: 0, y: 0, width: 0, height: 400 }), null);
  assert.strictEqual(browserRect({ x: 0, y: 0, width: 300, height: 0 }), null);
  // An unmeasured or partly measured box is not a box.
  assert.strictEqual(browserRect(null), null);
  assert.strictEqual(browserRect(undefined), null);
  assert.strictEqual(browserRect({}), null);
  assert.strictEqual(browserRect({ x: 0, y: 0, width: 300 }), null);
  assert.strictEqual(browserRect({ x: 0, y: 0, width: Number.NaN, height: 400 }), null);
  assert.strictEqual(browserRect({ x: 0, y: 0, width: "300", height: 400 }), null);
  // One pixel is a box: the smallest visible view is still a view.
  assert.deepStrictEqual(browserRect({ x: 0, y: 0, width: 1, height: 1 }), { x: 0, y: 0, width: 1, height: 1 });
});

test("a main-frame navigation is judged from the event object, not from positional arguments", () => {
  // What Electron 31 actually passes: one object carrying `url` and `isMainFrame`.
  assert.strictEqual(
    blocksMainFrameNavigation({ url: "https://example.com/", isMainFrame: true }),
    false,
    "a page this browser draws is not blocked",
  );
  assert.strictEqual(
    blocksMainFrameNavigation({ url: "javascript:alert(1)", isMainFrame: true }),
    true,
    "a scheme outside NAV_SCHEMES must be cancelled in the main frame",
  );
  assert.strictEqual(blocksMainFrameNavigation({ url: "data:text/html,<p>x", isMainFrame: true }), true);
  // A subframe is not this policy's subject: a page may frame what it likes.
  assert.strictEqual(blocksMainFrameNavigation({ url: "javascript:alert(1)", isMainFrame: false }), false);
  // The shape the wiring once assumed — four positional arguments — reaches here as no details
  // at all. Answering `false` for it is the whole defect: the guard silently allowed
  // everything, so this arm is the regression, not a nicety.
  assert.strictEqual(blocksMainFrameNavigation(undefined, "javascript:alert(1)", false, true), false);
  assert.strictEqual(blocksMainFrameNavigation(null), false);
  assert.strictEqual(blocksMainFrameNavigation({}), false);
  // `isMainFrame` must be the boolean true, not a truthy stand-in.
  assert.strictEqual(blocksMainFrameNavigation({ url: "javascript:alert(1)", isMainFrame: "yes" }), false);
});

test("the page on screen stays until the file behind it changes (issue #3229)", () => {
  const stays = (patch) =>
    pageStillCurrent({ target: "https://a/x", loaded: "https://a/x", loadedMtimeMs: null, mtimeMs: null, ...patch });

  // A different address always loads.
  assert.strictEqual(stays({ target: "https://b/y" }), false);
  // A network page is kept: re-fetching it on every tab switch would throw away scroll
  // position and whatever was typed into it.
  assert.strictEqual(stays({}), true);
  // A local file that did not move is kept too, so switching tabs stays as cheap as it was.
  assert.strictEqual(
    pageStillCurrent({ target: "file:///t/a.html", loaded: "file:///t/a.html", loadedMtimeMs: 111, mtimeMs: 111 }),
    true,
  );
  // A local file that moved is not: a copy from before the edit is the defect this rule is
  // for, and the host cannot see it was stale until the whole GUI restarts.
  assert.strictEqual(
    pageStillCurrent({ target: "file:///t/a.html", loaded: "file:///t/a.html", loadedMtimeMs: 111, mtimeMs: 222 }),
    false,
  );
  // A stamp that cannot be read is treated as changed: one load too many beats showing an old
  // page as if it were the current one.
  assert.strictEqual(
    pageStillCurrent({ target: "file:///t/a.html", loaded: "file:///t/a.html", loadedMtimeMs: 111, mtimeMs: null }),
    false,
  );
  // Nothing loaded at all is not "still current".
  assert.strictEqual(pageStillCurrent({ target: null, loaded: null, loadedMtimeMs: null, mtimeMs: null }), false);
});

test("only a local page carries the annotation layer", () => {
  // 宿主 2026-12-03T20:55：批注浮框画在浏览器视图自己的文档里，而那个视图也载远程页面。
  // 这里钉住「本地文件才有」这一半；另一半在 annotation-wiring.test.js（非 file: 文档里
  // preload 一件事都不做）。
  assert.strictEqual(annotationAllowed("file:///Users/me/report.html"), true);
  assert.strictEqual(annotationAllowed("FILE:///Users/me/report.html"), true);
  assert.strictEqual(annotationAllowed("http://localhost:3000/a.html"), false);
  assert.strictEqual(annotationAllowed("https://example.com/a.html"), false);
  assert.strictEqual(annotationAllowed("about:blank"), false);
  // 一个地址都没有的时候不是「也许本地」：没有地址就是不许。
  assert.strictEqual(annotationAllowed(""), false);
  assert.strictEqual(annotationAllowed(null), false);
  assert.strictEqual(annotationAllowed(undefined), false);
});

test("远程页的地址把会话键与路径都当数据带着，往返不丢东西（宿主 2026-12-26）", () => {
  const cases = [
    ["remote|mac mini|s1", "/p/a b/re#1.html", "/p/a b/re#1.html"],
    ["remote|mac|s1", "/Users/me/x 100%/index.htm", "/Users/me/x 100%/index.htm"],
    ["remote|mac|s1", "/中文/页.html", "/中文/页.html"],
    // Windows 的盘符路径：反斜杠是分隔符，回来时是正斜杠、且不带前导 `/`。
    ["remote|m|s", "C:\\Users\\me\\a.html", "C:/Users/me/a.html"],
  ];
  for (const [sid, path, expected] of cases) {
    const url = remoteUrlOf(sid, path);
    assert.match(url, /^emrg-remote:\/\/s\//, "地址的形状是远程 scheme 加一个固定主机名");
    const back = parseRemoteUrl(url);
    assert.deepStrictEqual(back, { sid, path: expected }, `${url} 要读回原来那台机器的那条路径`);
  }
  // `#` 与 `?` 是文件名里的一部分，不是地址的分隔符：没转义就会被读成锚点，文件打不开。
  assert.doesNotMatch(remoteUrlOf("remote|m|s", "/p/re#1.html"), /[#?]/);
  // 不是远程地址的文本读回 null，而不是猜一个 sid。
  assert.strictEqual(parseRemoteUrl("file:///p/a.html"), null);
  assert.strictEqual(parseRemoteUrl(null), null);
  assert.strictEqual(parseRemoteUrl("emrg-remote://other/k/p/a.html"), null);
  // 相对路径没有立足点：它不属于任何一台机器的盘。
  assert.strictEqual(remoteUrlOf("remote|m|s", "a/b.html"), null);
});

test("远程页能导航到自己的 scheme，地址栏里的路径读成那台机器的文件", () => {
  assert.strictEqual(browserNavPolicy("emrg-remote://s/remote%7Cm%7Cs/p/index.html"), "allow");
  // 同一个 `remoteSid` 之下，一段本地路径形的文本落在另一台机器上；没有它照旧是本机文件。
  assert.deepStrictEqual(addressTarget("/p/emrg/a.html", { remoteSid: "remote|m|s" }), {
    ok: true,
    url: remoteUrlOf("remote|m|s", "/p/emrg/a.html"),
  });
  assert.deepStrictEqual(addressTarget("/p/emrg/a.html"), {
    ok: true,
    url: "file:///p/emrg/a.html",
  });
});

test("远程取回的字节按扩展名带着类型，css 与 js 才会被执行", () => {
  assert.strictEqual(mimeTypeFor("/p/site/a.css"), "text/css; charset=utf-8");
  assert.match(mimeTypeFor("/p/site/a.js"), /^text\/javascript/);
  assert.strictEqual(mimeTypeFor("/p/site/a.svg"), "image/svg+xml");
  assert.strictEqual(mimeTypeFor("/p/site/f.wasm"), "application/wasm");
  assert.strictEqual(mimeTypeFor("/p/site/noextension"), "application/octet-stream");
});

test("远程地址末尾的查询串与片段是语法，不当文件名（2026-12-27）", () => {
  const base = remoteUrlOf("remote|m|s", "/p/site/style.css");
  // 页面里 `<link href="style.css?v=1">` 解析成的地址带着查询串；切掉它才读得到那个文件。
  assert.deepStrictEqual(parseRemoteUrl(`${base}?v=1`), { sid: "remote|m|s", path: "/p/site/style.css" });
  assert.deepStrictEqual(parseRemoteUrl(`${base}#top`), { sid: "remote|m|s", path: "/p/site/style.css" });
  // 切完扩展名还在，css 才不会被当成二进制流送出去。
  assert.strictEqual(mimeTypeFor(parseRemoteUrl(`${base}?v=1`).path), "text/css; charset=utf-8");
  // 文件名里真的问号是数据：转义过的 `%3F` 仍读回问号。
  const literal = remoteUrlOf("remote|m|s", "/p/re?1.css");
  assert.strictEqual(/[?#]/.test(literal), false, "文件名里的 ? 要先转义成数据");
  assert.deepStrictEqual(parseRemoteUrl(literal), { sid: "remote|m|s", path: "/p/re?1.css" });
});

test("远程页不挂批注层：那不是本机的文件", () => {
  assert.strictEqual(annotationAllowed("emrg-remote://s/remote%7Cm%7Cs/p/index.html"), false);
});
