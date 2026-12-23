/* Ophelia static link shim.
   The static export writes every page to /p/<slug>.html and has no server route
   for /wiki/<slug>, /tag/<tag>, /fragments or /fragment/<slug>. Pages written
   with pretty links would 404 on Cloudflare Pages, so resolve them client-side.

   Added Nov 25: /fragments and /fragment/<slug>. The Fragments index was built
   as a site page, but every link to it pointed at a path that never existed on
   the static host, so the roof didn't fit the house. Same fix as /wiki. */
(function () {
  var path = location.pathname.replace(/\/+$/, "");
  var m = path.match(/^\/(wiki|tag|fragment)\/(.+)$/);
  if (m) {
    var kind = m[1];
    var slug = decodeURIComponent(m[2]).replace(/\s+/g, "-");
    var target =
      kind === "wiki"   ? "/p/" + slug :
      kind === "tag"    ? "/p/tag-" + slug :
                          "/p/fragment-" + slug;
    if (location.pathname + location.search !== target) location.replace(target);
    return;
  }
  if (path === "/fragments") {
    location.replace("/p/fragments");
  }
})();
