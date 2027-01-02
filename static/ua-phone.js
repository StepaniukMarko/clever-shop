/* Ukrainian phone mask helper (Phase 2E). Pure functions, no DOM: unit-tested under Node (tests/test_phone_mask.py).
 *
 * The checkout field is pre-filled with "+380 " on focus. The former mask then treated every typed digit as part of the number,
 * so the most common way to write a number, "050 123 45 67" (leading 0), became "+380 05 012 34 56", and "+380501234567" became
 * "+380 38 050 12 34": a well-formed but WRONG number that the server accepted and the shop could not call.
 * national() returns the 9 significant digits (never starting with 0) whatever form the customer typed or pasted. */
(function (root) {
    function national(raw) {
        var d = String(raw == null ? '' : raw).replace(/\D/g, '');
        if (d === '' || '380'.indexOf(d) === 0) return '';          // nothing yet, or only (a part of) the country code
        for (var i = 0; i < 2 && d.indexOf('380') === 0; i++) d = d.slice(3);   // country code (and a second one typed after the pre-fill)
        if (d.length > 9 && d.indexOf('80') === 0) d = d.slice(2);  // old "8 0XX ..." trunk form
        if (d.charAt(0) === '0') d = d.slice(1);                    // national trunk zero: 0501234567
        return d.slice(0, 9);
    }
    function format(raw) {
        var n = national(raw), out = '+380 ';
        if (n.length) out += n.slice(0, 2);
        if (n.length > 2) out += ' ' + n.slice(2, 5);
        if (n.length > 5) out += ' ' + n.slice(5, 7);
        if (n.length > 7) out += ' ' + n.slice(7, 9);
        return out;
    }
    var api = { national: national, format: format };
    root.UAPhone = api;
    if (typeof module !== 'undefined' && module.exports) module.exports = api;
})(typeof window !== 'undefined' ? window : this);
