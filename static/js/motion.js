// Small movements that need to know where the page is: the shadow under the
// bar once the page has scrolled, and the parts further down that rise as
// they come into view. Nothing here changes what a page holds or does.
(function () {
    const bar = document.querySelector(".navbar");
    if (bar) {
        const markTheBar = function () { bar.classList.toggle("is-over-content", window.scrollY > 6); };
        markTheBar();
        window.addEventListener("scroll", markTheBar, { passive: true });
    }

    const stayStill = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    if (stayStill || !("IntersectionObserver" in window) || document.body.classList.contains("is-embedded")) return;

    // Only what starts below the bottom of the window waits. What is already on screen is left alone.
    const further = Array.from(document.querySelectorAll(".analytics-block, .team-section, .service-item, .profile-incident, .team-panel"))
        .filter(function (part) { return part.getBoundingClientRect().top > window.innerHeight; });
    if (!further.length) return;
    const watcher = new IntersectionObserver(function (seen) {
        seen.forEach(function (entry) {
            if (!entry.isIntersecting) return;
            entry.target.classList.add("is-in-view");
            watcher.unobserve(entry.target);
        });
    }, { rootMargin: "0px 0px -8% 0px" });
    further.forEach(function (part) {
        part.classList.add("waits-below");
        watcher.observe(part);
    });
})();
