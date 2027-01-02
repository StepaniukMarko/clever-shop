/* Adds the CSRF token to every same-origin state-changing fetch() (Phase 2F), so pages do not have to do it one by one.
 * The token is requested only when the first such request is made: ordinary browsing sets no session cookie. If the server answers
 * "X-CSRF-Failed" (session was renewed in another tab), the request was NOT processed, so it is safe to repeat it once. */
(function () {
    var orig = window.fetch.bind(window), pending = null;
    function token(fresh) {
        if (fresh || !pending) {
            pending = orig('/api/csrf-token', { credentials: 'same-origin', cache: 'no-store' })
                .then(function (r) { if (!r.ok) throw new Error('csrf'); return r.json(); })
                .then(function (j) { return j.token; })
                .catch(function (e) { pending = null; throw e; });
        }
        return pending;
    }
    window.fetch = function (input, init) {
        var isReq = typeof Request !== 'undefined' && input instanceof Request;
        var method = ((init && init.method) || (isReq && input.method) || 'GET').toUpperCase();
        var url = new URL(isReq ? input.url : String(input), location.href);
        if (url.origin !== location.origin || method === 'GET' || method === 'HEAD' || method === 'OPTIONS') return orig(input, init);
        function send(t) {
            var h = new Headers((init && init.headers) || (isReq ? input.headers : undefined));
            h.set('X-CSRFToken', t);
            return orig(isReq ? input.clone() : input, Object.assign({}, init, { headers: h, credentials: 'same-origin' }));
        }
        return token(false).then(send).then(function (r) {
            return r.headers.get('X-CSRF-Failed') ? token(true).then(send) : r;
        });
    };
})();
