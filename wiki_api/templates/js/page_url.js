// The same URL `markup.page_url()` builds: no ".md", except for the names the
// server lists in WIKI_PAGE_URL_KEEPS_MD.
function wikiPageUrl(path) {
  const name = path.replace(/\.md$/, "");
  const shown = new RegExp(WIKI_PAGE_URL_KEEPS_MD).test(name) ? path : name;
  return "/wiki/" + shown.split("/").map(encodeURIComponent).join("/");
}
