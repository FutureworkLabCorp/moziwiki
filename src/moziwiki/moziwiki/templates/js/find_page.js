(function setup() {
  // The box above the page list: finds pages by name, and sections by heading.
  // Both come from `/sections` when the reader turns to the box, because
  // collecting the headings reads every page. Until then there are the names
  // in the list, which may stop before the last page.
  var MAX_ROWS = 100;

  var nav = document.querySelector("nav.sidebar");
  var input = nav && nav.querySelector(".sidebar-find");
  if (!input) {
    // A theme may put the list further down, which is not parsed yet.
    if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", setup);
    return;
  }

  // macOS and some editors write Hangul and accents decomposed.
  function fold(text) {
    return text.normalize("NFC").toLowerCase();
  }

  var tree = nav.querySelector(".sidebar-pages");
  var pages = Array.prototype.map.call(tree.querySelectorAll(".sidebar-tree a"), function (link) {
    var folder = link.closest("details[data-folder]");
    var name = (folder ? folder.getAttribute("data-folder") + "/" : "") + link.textContent;
    return { url: link.getAttribute("href"), name: name, key: fold(name), sections: [] };
  });

  var results = document.createElement("ul");
  results.className = "sidebar-tree sidebar-results";
  results.hidden = true;
  var status = document.createElement("p");
  status.className = "sidebar-status";
  status.setAttribute("role", "status");
  input.after(status, results);

  var loading = null;
  var note = "";

  function load() {
    if (loading) return;
    note = "Loading…";
    loading = fetch("/sections")
      .then(function (response) {
        if (!response.ok) throw new Error(response.status);
        return response.json();
      })
      .then(function (found) {
        pages = found.map(function (page) {
          var name = page.path.replace(/\.md$/, "");
          var sections = page.sections.map(function (section) {
            return { url: page.url + "#" + encodeURIComponent(section.id), name: section.text, key: fold(section.text) };
          });
          return { url: page.url, name: name, key: fold(name), sections: sections };
        });
        note = "";
      })
      .catch(function () {
        note = "The pages could not be loaded; only the list below was searched.";
        loading = null; // the next turn to the box tries again
      })
      .then(show);
  }

  var left = 0; // rows this list still takes

  function row(target, list) {
    left -= 1;
    var link = document.createElement("a");
    link.href = target.url;
    link.textContent = target.name;
    var item = document.createElement("li");
    item.appendChild(link);
    list.appendChild(item);
    return item;
  }

  function show() {
    var words = fold(input.value).split(/\s+/).filter(Boolean);
    function matches(target) {
      return words.every(function (word) {
        return target.key.includes(word);
      });
    }

    tree.hidden = words.length > 0;
    results.hidden = !tree.hidden;
    results.textContent = "";
    status.textContent = "";
    if (!words.length) return;

    var byName = [];
    var bySection = [];
    pages.forEach(function (page) {
      var hit = { page: page, sections: page.sections.filter(matches) };
      if (matches(page)) byName.push(hit);
      else if (hit.sections.length) bySection.push(hit);
    });

    var hits = byName.concat(bySection);
    var rows = hits.reduce(function (sum, hit) {
      return sum + 1 + hit.sections.length;
    }, 0);
    left = MAX_ROWS;
    hits.forEach(function (hit) {
      if (left <= 0) return;
      var item = row(hit.page, results);
      var list = document.createElement("ul");
      hit.sections.slice(0, left).forEach(function (section) {
        row(section, list);
      });
      if (list.firstChild) item.appendChild(list);
    });
    var said = !hits.length ? "No page or section found." : rows > MAX_ROWS ? "Only the first " + MAX_ROWS + " are shown." : "";
    status.textContent = [said, note].filter(Boolean).join(" ");
  }

  input.addEventListener("focus", load);
  input.addEventListener("input", show);
  input.hidden = false;
})();
