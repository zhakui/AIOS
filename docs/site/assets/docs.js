(function () {
  document.querySelectorAll("[data-copy]").forEach(function (button) {
    button.addEventListener("click", function () {
      var code = button.closest(".example").querySelector("code");
      if (!code) return;
      var text = code.textContent;
      var done = function () {
        button.textContent = "已复制";
        setTimeout(function () { button.textContent = "复制"; }, 1400);
      };
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(text).then(done, function () {});
      } else {
        var area = document.createElement("textarea");
        area.value = text; document.body.appendChild(area); area.select();
        try { document.execCommand("copy"); done(); } catch (e) {}
        document.body.removeChild(area);
      }
    });
  });

  document.querySelectorAll("input[data-search]").forEach(function (input) {
    var body = document.getElementById(input.dataset.search);
    if (!body) return;
    input.addEventListener("input", function () {
      var needle = input.value.trim().toLowerCase();
      body.querySelectorAll("tr[data-search-text]").forEach(function (row) {
        row.hidden = needle !== "" && row.dataset.searchText.indexOf(needle) === -1;
      });
    });
  });

  if ("IntersectionObserver" in window) {
    var links = Array.prototype.slice.call(
      document.querySelectorAll(".manual-toc a[href^='#']"));
    var byId = {};
    links.forEach(function (link) {
      byId[decodeURIComponent(link.getAttribute("href").slice(1))] = link;
    });
    var observer = new IntersectionObserver(function (entries) {
      entries.forEach(function (entry) {
        if (!entry.isIntersecting) return;
        links.forEach(function (link) { link.classList.remove("active"); });
        var link = byId[entry.target.id];
        if (link) { link.classList.add("active"); }
      });
    }, { rootMargin: "-20% 0px -70% 0px" });
    document.querySelectorAll(".manual-section").forEach(function (section) {
      observer.observe(section);
    });
  }
})();
