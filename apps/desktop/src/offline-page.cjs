'use strict';

// What the club app shows when the dashboard cannot be reached: right after the
// computer starts (Windows opens vivoo before the network is up), or when the
// internet drops. It used to be a plain "vivoo no pudo conectarse con el
// servidor." that stayed on screen until somebody reloaded by hand (18 Dec
// 2026) — while the capture itself had reconnected on its own seconds later.
// Now the page tries again by itself until the dashboard answers.

const RETRY_SECONDS = 5;

/** A page the window shows (a navigation), not a call made by the dashboard itself. */
function wantsPage(request) {
  if ((request.method || 'GET') !== 'GET') return false;
  const dest = request.headers['sec-fetch-dest'];
  if (dest) return dest === 'document';
  return String(request.headers.accept || '').includes('text/html');
}

function offlinePage(retrySeconds = RETRY_SECONDS) {
  return `<!DOCTYPE html>
<html lang="es"><head><meta charset="utf-8"><title>vivoo · conectando</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
  *{box-sizing:border-box;margin:0}
  html,body{height:100%}
  body{display:grid;place-items:center;font-family:'Plus Jakarta Sans',system-ui,-apple-system,'Segoe UI',sans-serif;background:#f3f4f8;color:#161c22;-webkit-font-smoothing:antialiased}
  @media (prefers-color-scheme: dark){body{background:#0b0f1a;color:#f2f3f7}.card{background:#121829!important;border-color:#1f2536!important}p{color:#a7adbd!important}}
  .card{width:min(520px,calc(100% - 48px));padding:48px 40px;text-align:center;background:#fff;border:1px solid #e4e6ee;border-radius:28px;box-shadow:0 24px 60px -36px rgba(22,28,34,.35)}
  .ring{width:56px;height:56px;margin:0 auto 26px;border-radius:50%;border:5px solid rgba(0,15,255,.15);border-top-color:#000fff;animation:spin 1s linear infinite}
  @keyframes spin{to{transform:rotate(360deg)}}
  @media (prefers-reduced-motion: reduce){.ring{animation:none}}
  h1{font-size:28px;font-weight:800;letter-spacing:-.02em}
  p{margin-top:12px;font-size:17px;line-height:1.5;color:#4b5563}
  small{display:block;margin-top:22px;font-size:14px;color:#8a93a6}
</style></head>
<body><main class="card" role="status" aria-live="polite">
  <div class="ring" aria-hidden="true"></div>
  <h1>Conectando con vivoo…</h1>
  <p>Todavía no hay conexión con el servidor. Esta pantalla se abre sola apenas vuelva internet.</p>
  <small>Si hay un partido grabándose, sigue grabando en esta computadora.</small>
</main>
<script>setTimeout(function(){ location.reload(); }, ${Math.max(1, Math.round(retrySeconds)) * 1000});</script>
</body></html>`;
}

module.exports = { RETRY_SECONDS, offlinePage, wantsPage };
