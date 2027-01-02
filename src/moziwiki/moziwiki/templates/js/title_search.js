(function () {
  // Suggests pages by name under the header's search, from the plugin
  // TitleSearch. Without it the form still goes to the list of the pages found.
  document.querySelectorAll(".search-form").forEach(function (form) {
    var input = form.elements.value;
    // The other one searches what is in the pages.
    if (!input || form.elements.action.value !== "titlesearch") return;
    var list = document.createElement("div");
    list.className = "title-list";
    list.id = input.id + "-titles";
    list.setAttribute("role", "listbox");
    list.setAttribute("aria-label", "Pages");
    form.appendChild(list);
    input.setAttribute("role", "combobox");
    input.setAttribute("aria-autocomplete", "list");
    input.setAttribute("aria-controls", list.id);

    var at = -1; // the chosen row; -1 is the text itself
    var timer;
    var turn = 0; // an answer to an earlier one is dropped
    var typed = input.value;
    var shown = ""; // what the rows were found for

    function stop() {
      clearTimeout(timer);
      turn += 1;
    }

    function choose(next) {
      var rows = list.children;
      if (rows[at]) rows[at].setAttribute("aria-selected", "false");
      at = next;
      if (rows[at]) {
        rows[at].setAttribute("aria-selected", "true");
        rows[at].scrollIntoView({ block: "nearest" });
        input.setAttribute("aria-activedescendant", rows[at].id);
      } else input.removeAttribute("aria-activedescendant");
    }

    function show(pages) {
      shown = typed;
      list.textContent = "";
      pages.forEach(function (page, i) {
        var row = document.createElement("a");
        row.id = list.id + "-" + i;
        row.href = page.url;
        row.textContent = page.name;
        row.tabIndex = -1;
        row.setAttribute("role", "option");
        row.setAttribute("aria-selected", "false");
        list.appendChild(row);
      });
      list.hidden = !pages.length;
      input.setAttribute("aria-expanded", String(!list.hidden));
      choose(-1);
    }

    function ask() {
      var q = input.value;
      var mine = turn;
      if (!q.trim()) return show([]);
      fetch("/wiki?action=titlesearch&q=" + encodeURIComponent(q))
        .then(function (response) {
          return response.ok ? response.json() : [];
        })
        .catch(function () {
          return [];
        })
        .then(function (pages) {
          if (mine === turn) show(pages);
        });
    }

    input.addEventListener("input", function () {
      // Finishing a composed syllable says so again without changing the text.
      if (input.value === typed) return;
      typed = input.value;
      stop();
      choose(-1); // it was for the text before
      timer = setTimeout(ask, 100);
    });
    input.addEventListener("keydown", function (event) {
      // While a syllable is composed the key belongs to the input method.
      if (event.isComposing || list.hidden) return;
      // The rows are for the text before, until the answer to this one comes.
      if (shown !== typed && event.key !== "Escape") return;
      var rows = list.children.length;
      if (event.key === "ArrowDown") choose(at + 1 < rows ? at + 1 : -1);
      else if (event.key === "ArrowUp") choose(at < 0 ? rows - 1 : at - 1);
      else if (event.key === "Escape") show([]);
      else if (event.key === "Enter" && at >= 0) list.children[at].click();
      else return;
      stop(); // a late answer would take the choice away, or open the list again
      event.preventDefault();
    });
    input.addEventListener("blur", function () {
      stop();
      show([]);
    });
    // Keeps the box focused, so that its blur does not take the row away from the click.
    list.addEventListener("mousedown", function (event) {
      event.preventDefault();
    });
    show([]);
  });
})();
