#!/usr/bin/env node
import fs from 'node:fs';
import lighthouse, { desktopConfig, generateReport } from 'lighthouse';
import puppeteer from 'puppeteer-core';

function readConfigAndWatchStdin(onParentEof) {
  return new Promise((resolve, reject) => {
    let buf = '';
    let resolved = false;
    let eofFired = false;
    process.stdin.setEncoding('utf8');
    process.stdin.on('data', (chunk) => {
      if (resolved) return;
      buf += chunk;
      const nl = buf.indexOf('\n');
      if (nl !== -1) {
        resolved = true;
        const line = buf.slice(0, nl).trim();
        try {
          resolve(JSON.parse(line));
        } catch (err) {
          reject(err);
        }
      }
    });
    const handleEof = () => {
      if (eofFired) return;
      eofFired = true;
      if (!resolved) {
        resolved = true;
        if (buf.trim()) {
          try {
            resolve(JSON.parse(buf.trim()));
            onParentEof();
            return;
          } catch {}
        }
        reject(new Error('stdin closed before config payload was received'));
      } else {
        onParentEof();
      }
    };
    process.stdin.once('end', handleEof);
    process.stdin.once('close', handleEof);
    process.stdin.once('error', handleEof);
    process.stdin.resume();
  });
}

async function main() {
  let browser;
  let targetId = null;
  let createdTargetHere = false;
  let cleanupPromise = null;
  let exiting = false;
  let finished = false;
  let parentDied = false;
  let mode = 'retained';
  let userDataDir = null;
  let cleanupPaths = [];

  const doCleanup = async () => {
    if (browser) {
      if (mode === 'baseline') {
        const proc = browser.process();
        try {
          await browser.close();
        } catch {}
        if (proc && proc.exitCode === null) {
          try {
            proc.kill('SIGKILL');
          } catch {}
          await new Promise((resolve) => {
            const timer = setTimeout(resolve, 1000);
            proc.once('exit', () => {
              clearTimeout(timer);
              resolve();
            });
          });
        }
      } else {
        if (targetId && (createdTargetHere || parentDied)) {
          try {
            const s = await browser.target().createCDPSession();
            await s.send('Target.closeTarget', { targetId });
            await s.detach().catch(() => {});
          } catch {}
        }
        try {
          await browser.disconnect();
        } catch {}
      }
    }
    if (parentDied) {
      if (mode === 'baseline' && userDataDir) {
        try {
          fs.rmSync(userDataDir, { recursive: true, force: true });
        } catch {}
      }
      for (const p of cleanupPaths) {
        if (!p) continue;
        try {
          const st = fs.statSync(p);
          if (st.isFile() && st.size === 0) {
            fs.unlinkSync(p);
          }
        } catch {}
      }
    }
  };

  const cleanup = () => {
    cleanupPromise ??= doCleanup();
    return cleanupPromise;
  };

  const onSignal = (sig) => {
    if (sig === 'PARENT_EOF') {
      parentDied = true;
    }
    if (exiting) return;
    exiting = true;
    void cleanup().finally(() => {
      process.exit(sig === 'SIGINT' ? 130 : sig === 'SIGTERM' ? 143 : 129);
    });
  };
  process.once('SIGINT', () => onSignal('SIGINT'));
  process.once('SIGTERM', () => onSignal('SIGTERM'));
  process.once('SIGHUP', () => onSignal('SIGHUP'));

  let cfg;
  try {
    cfg = await readConfigAndWatchStdin(() => {
      if (!finished) {
        onSignal('PARENT_EOF');
      }
    });
  } catch (err) {
    console.error(JSON.stringify({ ok: false, error: err instanceof Error ? err.message : String(err) }));
    process.exit(1);
  }

  const {
    mode: cfgMode = 'retained',
    wsUrl,
    targetId: providedTargetId,
    executablePath,
    userDataDir: cfgUserDataDir,
    cookies = [],
    url,
    preset = 'mobile',
    categories = ['performance'],
    disableStorageReset = true,
    bypassCache = false,
    throttlingMethod = 'simulate',
    jsonPath,
    htmlPath,
    finalJsonPath,
    finalHtmlPath,
  } = cfg;
  mode = cfgMode;
  userDataDir = cfgUserDataDir || null;
  targetId = providedTargetId || null;
  cleanupPaths = [jsonPath, htmlPath, finalJsonPath, finalHtmlPath].filter(Boolean);

  try {
    let page;
    let target;

    if (mode === 'baseline') {
      browser = await puppeteer.launch({
        executablePath,
        pipe: true,
        headless: 'new',
        userDataDir,
        defaultViewport: null,
        handleSIGINT: false,
        handleSIGTERM: false,
        handleSIGHUP: false,
        args: [
          '--no-first-run',
          '--no-default-browser-check',
          '--use-mock-keychain',
          '--password-store=basic',
          'about:blank',
        ],
      });
      if (parentDied || exiting) {
        cleanupPromise = null;
        await cleanup();
        process.exit(129);
      }
      const pages = await browser.pages();
      page = pages[0] || (await browser.newPage());
      target = page.target();
      if (Array.isArray(cookies) && cookies.length > 0) {
        const bSession = await browser.target().createCDPSession();
        await bSession.send('Storage.setCookies', { cookies });
        await bSession.detach().catch(() => {});
      }
    } else {
      browser = await puppeteer.connect({
        browserWSEndpoint: wsUrl,
        defaultViewport: null,
      });
      if (!targetId) {
        const bSession = await browser.target().createCDPSession();
        const created = await bSession.send('Target.createTarget', {
          url: 'about:blank',
          background: true,
        });
        targetId = created.targetId;
        createdTargetHere = true;
        await bSession.detach().catch(() => {});
      }
      target = await browser.waitForTarget(
        t => t._targetId === targetId || (typeof t._getTargetInfo === 'function' && t._getTargetInfo()?.targetId === targetId),
        { timeout: 10000 }
      );
      page = await target.page();
      if (!page) {
        throw new Error(`Could not attach Puppeteer page to target ${targetId}`);
      }
    }

    await page.emulateFocusedPage(true);

    if (bypassCache) {
      const applyBypass = async (session) => {
        await session.send('Network.enable').catch(() => {});
        await session.send('Network.setCacheDisabled', { cacheDisabled: true }).catch(() => {});
        await session.send('Network.setBypassServiceWorker', { bypass: true }).catch(() => {});
      };
      const origCreateSession = target.createCDPSession.bind(target);
      target.createCDPSession = async (...args) => {
        const session = await origCreateSession(...args);
        await applyBypass(session);
        const origSend = session.send.bind(session);
        session.send = async (method, params, ...rest) => {
          if (method === 'Network.setCacheDisabled') {
            return origSend(method, { ...(params || {}), cacheDisabled: true }, ...rest);
          }
          if (method === 'Network.setBypassServiceWorker') {
            return origSend(method, { ...(params || {}), bypass: true }, ...rest);
          }
          const res = await origSend(method, params, ...rest);
          if (method === 'Network.enable') {
            await origSend('Network.setCacheDisabled', { cacheDisabled: true }).catch(() => {});
            await origSend('Network.setBypassServiceWorker', { bypass: true }).catch(() => {});
          }
          return res;
        };
        return session;
      };
      const pageSession = await page.createCDPSession();
      await applyBypass(pageSession);
    }

    const lhConfig = preset === 'desktop' ? desktopConfig : undefined;
    const flags = {
      disableStorageReset: Boolean(disableStorageReset),
      onlyCategories: categories,
      throttlingMethod,
      logLevel: 'error',
    };

    const runnerResult = await lighthouse(url, flags, lhConfig, page);
    if (!runnerResult || !runnerResult.lhr) {
      throw new Error('Lighthouse returned empty result');
    }

    const lhr = runnerResult.lhr;
    const finalUrl = lhr.finalDisplayedUrl || lhr.finalUrl || page.url() || url;
    const runtimeError = lhr.runtimeError && lhr.runtimeError.code ? lhr.runtimeError : null;
    const runWarnings = Array.isArray(lhr.runWarnings)
      ? lhr.runWarnings.filter(w => typeof w === 'string' && w.trim()).slice(0, 3)
      : [];
    const perfScore = lhr.categories?.performance?.score ?? null;

    if (jsonPath) {
      const jsonStr = generateReport(lhr, 'json');
      fs.writeFileSync(jsonPath, jsonStr, { mode: 0o600 });
      fs.chmodSync(jsonPath, 0o600);
    }

    if (runtimeError) {
      console.log(JSON.stringify({
        ok: false,
        runtimeErrorCode: runtimeError.code,
        error: runtimeError.message || runtimeError.code,
        runtimeError: { code: runtimeError.code, message: runtimeError.message || '' },
        runWarnings,
        finalUrl,
        targetId,
      }));
      process.exitCode = 1;
      return;
    }

    if (perfScore === null || typeof perfScore !== 'number') {
      console.log(JSON.stringify({
        ok: false,
        runtimeErrorCode: 'NO_SCORE',
        error: 'Lighthouse returned null performance score',
        runtimeError: runtimeError ? { code: runtimeError.code, message: runtimeError.message || '' } : null,
        runWarnings,
        finalUrl,
        targetId,
      }));
      process.exitCode = 1;
      return;
    }

    if (htmlPath) {
      const htmlStr = generateReport(lhr, 'html');
      fs.writeFileSync(htmlPath, htmlStr, { mode: 0o600 });
      fs.chmodSync(htmlPath, 0o600);
    }

    console.log(JSON.stringify({
      ok: true,
      finalUrl,
      targetId,
      score: perfScore,
    }));
  } catch (err) {
    console.log(JSON.stringify({
      ok: false,
      error: err instanceof Error ? err.message : String(err),
    }));
    process.exitCode = 1;
  } finally {
    finished = true;
    await cleanup();
    process.stdin.pause();
  }
}

await main();
