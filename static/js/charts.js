// The charts of the Analytics tab, drawn from the numbers that are already on
// the page. The server still writes every number as plain lists, so with this
// script missing, or with Show charts unticked, the page reads as it did before.
(function () {
    const analytics = document.querySelector(".analytics");
    if (!analytics) return;

    const SVG = "http://www.w3.org/2000/svg";
    const stayStill = window.matchMedia("(prefers-reduced-motion: reduce)").matches;

    function shape(name, attributes, parent) {
        const made = document.createElementNS(SVG, name);
        Object.keys(attributes).forEach(function (key) { made.setAttribute(key, attributes[key]); });
        if (parent) parent.appendChild(made);
        return made;
    }
    function wholeNumber(element) {
        const written = element ? element.textContent.trim() : "";
        return /^\d+$/.test(written) ? parseInt(written, 10) : null;
    }
    function move(element, frames, options) {
        if (stayStill || !element.animate) return;
        element.animate(frames, Object.assign({ fill: "backwards", easing: "cubic-bezier(0.2, 0.7, 0.2, 1)" }, options));
    }

    // A number climbs from zero to its value
    function countUp(element, milliseconds) {
        const target = wholeNumber(element);
        if (target === null || target === 0 || stayStill) return;
        const began = performance.now();
        function step(now) {
            const done = Math.min(1, (now - began) / milliseconds);
            element.textContent = String(Math.round(target * (1 - Math.pow(1 - done, 3))));
            if (done < 1) window.requestAnimationFrame(step);
        }
        element.textContent = "0";
        window.requestAnimationFrame(step);
    }

    // A curve through the points that never swings past a value it does not reach
    function curve(points) {
        if (points.length < 3) return "M" + points.map(function (point) { return point.join(","); }).join("L");
        const widths = [], slopes = [], tangents = [];
        for (let index = 0; index < points.length - 1; index += 1) {
            widths.push(points[index + 1][0] - points[index][0]);
            slopes.push((points[index + 1][1] - points[index][1]) / widths[index]);
        }
        tangents.push(slopes[0]);
        for (let index = 1; index < points.length - 1; index += 1) {
            tangents.push(slopes[index - 1] * slopes[index] <= 0 ? 0 : (slopes[index - 1] + slopes[index]) / 2);
        }
        tangents.push(slopes[slopes.length - 1]);
        for (let index = 0; index < slopes.length; index += 1) {
            if (slopes[index] === 0) {
                tangents[index] = 0;
                tangents[index + 1] = 0;
                continue;
            }
            const before = tangents[index] / slopes[index], after = tangents[index + 1] / slopes[index];
            const length = Math.hypot(before, after);
            if (length > 3) {
                tangents[index] = (3 / length) * before * slopes[index];
                tangents[index + 1] = (3 / length) * after * slopes[index];
            }
        }
        let path = "M" + points[0].join(",");
        for (let index = 0; index < points.length - 1; index += 1) {
            const third = widths[index] / 3;
            path += "C" + (points[index][0] + third) + "," + (points[index][1] + tangents[index] * third) + " " +
                (points[index + 1][0] - third) + "," + (points[index + 1][1] - tangents[index + 1] * third) + " " +
                points[index + 1].join(",");
        }
        return path;
    }

    // The top of the scale: the next round number above the highest count
    function roundTop(highest) {
        const steps = [5, 10, 15, 20, 25, 30, 40, 50, 75, 100, 150, 200, 300, 400, 500, 750, 1000, 1500, 2000];
        return steps.find(function (step) { return step >= highest; }) || Math.ceil(highest / 1000) * 1000;
    }

    // Tickets filed over time: a line over a soft fill, with a reading for the day under the pointer
    function drawOverTime() {
        const section = analytics.querySelector(".block-time");
        const list = section ? section.querySelector(".columns") : null;
        if (!list) return;
        const days = Array.from(list.querySelectorAll(".column")).map(function (column) {
            const name = column.querySelector(".column-name"), label = column.querySelector(".column-label");
            return {
                label: label ? label.textContent.trim() : "",
                name: name ? name.textContent.trim() : "",
                count: wholeNumber(column.querySelector(".column-count")) || 0,
                ahead: column.classList.contains("is-ahead"),
            };
        });
        const filed = days.filter(function (day) { return !day.ahead; });
        if (filed.length < 3) return;

        const colour = window.getComputedStyle(section).getPropertyValue("--bar").trim() || "#6a4ce2";
        const holder = document.createElement("div");
        holder.className = "line-chart";
        holder.setAttribute("aria-hidden", "true");
        const reading = document.createElement("div");
        reading.className = "line-reading";
        holder.appendChild(reading);
        list.before(holder);
        section.classList.add("has-line-chart");

        let firstTime = true;
        function draw() {
            const old = holder.querySelector("svg");
            if (old) old.remove();
            const width = holder.clientWidth, height = 290;
            if (!width) return;
            const left = 40, right = 16, top = 30, bottom = 32;
            const across = width - left - right, down = height - top - bottom;
            const scaleTop = roundTop(Math.max.apply(null, filed.map(function (day) { return day.count; })));
            const x = function (index) { return left + across * (days.length === 1 ? 0.5 : index / (days.length - 1)); };
            const y = function (count) { return top + down * (1 - count / scaleTop); };
            const svg = shape("svg", { viewBox: "0 0 " + width + " " + height, width: width, height: height });

            const fade = shape("linearGradient", { id: "line-chart-fade", x1: 0, y1: 0, x2: 0, y2: 1 }, shape("defs", {}, svg));
            shape("stop", { offset: "0", "stop-color": colour, "stop-opacity": "0.34" }, fade);
            shape("stop", { offset: "1", "stop-color": colour, "stop-opacity": "0.02" }, fade);

            for (let line = 0; line <= 5; line += 1) {
                const level = (scaleTop / 5) * line;
                shape("line", { x1: left, x2: width - right, y1: y(level), y2: y(level), class: line === 0 ? "line-floor" : "line-grid" }, svg);
                shape("text", { x: left - 10, y: y(level) + 4, class: "line-scale", "text-anchor": "end" }, svg).textContent = String(level);
            }
            const every = Math.ceil(days.length / 16);
            days.forEach(function (day, index) {
                if (index % every !== 0) return;
                shape("text", { x: x(index), y: height - 9, class: day.ahead ? "line-day is-ahead" : "line-day", "text-anchor": "middle" }, svg).textContent = day.label;
            });

            const points = filed.map(function (day) { return [x(days.indexOf(day)), y(day.count)]; });
            const path = curve(points);
            const area = shape("path", { d: path + "L" + points[points.length - 1][0] + "," + y(0) + "L" + points[0][0] + "," + y(0) + "Z", fill: "url(#line-chart-fade)" }, svg);
            const line = shape("path", { d: path, class: "line-stroke", stroke: colour }, svg);
            const highest = filed.reduce(function (best, day) { return day.count > best.count ? day : best; }, filed[0]);
            const dots = points.map(function (point, index) {
                return shape("circle", { cx: point[0], cy: point[1], r: 3.5, class: "line-dot", stroke: colour }, svg);
            });
            const peak = points[filed.indexOf(highest)];
            shape("text", { x: peak[0], y: peak[1] - 12, class: "line-peak", "text-anchor": "middle" }, svg).textContent = String(highest.count);

            const marker = shape("line", { y1: top - 6, y2: y(0), class: "line-marker" }, svg);
            const lit = shape("circle", { r: 6.5, class: "line-lit", fill: colour }, svg);
            holder.appendChild(svg);

            if (firstTime) {
                firstTime = false;
                const length = line.getTotalLength();
                line.style.strokeDasharray = length;
                move(line, [{ strokeDashoffset: length }, { strokeDashoffset: 0 }], { duration: 1300 });
                move(area, [{ opacity: 0 }, { opacity: 1 }], { duration: 900, delay: 500 });
                dots.forEach(function (dot, index) {
                    move(dot, [{ opacity: 0 }, { opacity: 1 }], { duration: 250, delay: 300 + (900 * index) / dots.length });
                });
                window.setTimeout(function () { line.style.strokeDasharray = "none"; }, 1500);
            }

            function show(index) {
                const day = filed[index], point = points[index];
                marker.setAttribute("x1", point[0]);
                marker.setAttribute("x2", point[0]);
                lit.setAttribute("cx", point[0]);
                lit.setAttribute("cy", point[1]);
                svg.classList.add("is-reading");
                reading.textContent = "";
                const count = document.createElement("strong");
                count.textContent = String(day.count);
                reading.appendChild(count);
                reading.appendChild(document.createTextNode(" ticket" + (day.count === 1 ? "" : "s") + ", " + day.name));
                reading.classList.add("is-shown");
                const half = reading.offsetWidth / 2;
                reading.style.left = Math.min(Math.max(point[0], half + 4), width - half - 4) + "px";
                reading.style.top = Math.max(point[1] - 14, 34) + "px";
            }
            function hide() {
                svg.classList.remove("is-reading");
                reading.classList.remove("is-shown");
            }
            svg.addEventListener("pointermove", function (event) {
                const at = event.clientX - svg.getBoundingClientRect().left;
                let nearest = 0;
                points.forEach(function (point, index) {
                    if (Math.abs(point[0] - at) < Math.abs(points[nearest][0] - at)) nearest = index;
                });
                show(nearest);
            });
            svg.addEventListener("pointerleave", hide);
        }
        draw();
        // With the chart on, the list under it is read by a screen reader and is not a stop for the Tab key
        const columns = Array.from(list.querySelectorAll(".column:not(.is-ahead)"));
        const charts = document.getElementById("analytics-charts");
        function leaveTheListToTheChart() {
            columns.forEach(function (column) { column.tabIndex = charts && !charts.checked ? 0 : -1; });
        }
        leaveTheListToTheChart();
        if (charts) charts.addEventListener("change", function () { leaveTheListToTheChart(); draw(); });
        let waiting = null;
        window.addEventListener("resize", function () {
            window.clearTimeout(waiting);
            waiting = window.setTimeout(draw, 120);
        });
    }

    // Tickets by severity: a ring, one arc for each level, beside the list that names them
    function drawSeverity() {
        const section = analytics.querySelector(".block-severity");
        const list = section ? section.querySelector(".bar-list") : null;
        if (!list) return;
        const rows = Array.from(list.querySelectorAll(".bar-row"));
        const levels = rows.map(function (row) {
            return { row: row, count: wholeNumber(row.querySelector(".bar-count")) || 0, colour: window.getComputedStyle(row).getPropertyValue("--bar").trim() || "#257de0" };
        });
        const total = levels.reduce(function (sum, level) { return sum + level.count; }, 0);
        if (!total) return;

        const holder = document.createElement("div");
        holder.className = "ring-chart";
        holder.setAttribute("aria-hidden", "true");
        const size = 200, radius = 74, around = 2 * Math.PI * radius, gap = 3;
        const svg = shape("svg", { viewBox: "0 0 " + size + " " + size, width: size, height: size }, null);
        shape("circle", { cx: size / 2, cy: size / 2, r: radius, class: "ring-track" }, svg);
        let turned = 0;
        levels.forEach(function (level, index) {
            if (!level.count) return;
            const share = (level.count / total) * around;
            const drawn = Math.max(share - gap, 1);
            const arc = shape("circle", {
                cx: size / 2, cy: size / 2, r: radius, class: "ring-arc", stroke: level.colour,
                "stroke-dasharray": drawn + " " + (around - drawn), "stroke-dashoffset": -turned,
                transform: "rotate(-90 " + size / 2 + " " + size / 2 + ")",
            }, svg);
            move(arc, [{ strokeDasharray: "0 " + around }, { strokeDasharray: drawn + " " + (around - drawn) }], { duration: 900, delay: 150 + index * 140 });
            level.arc = arc;
            turned += share;
        });
        const middle = shape("text", { x: size / 2, y: size / 2 + 4, class: "ring-total", "text-anchor": "middle" }, svg);
        middle.textContent = String(total);
        shape("text", { x: size / 2, y: size / 2 + 26, class: "ring-word", "text-anchor": "middle" }, svg).textContent = total === 1 ? "ticket" : "tickets";
        holder.appendChild(svg);
        list.before(holder);
        section.classList.add("has-ring-chart");
        countUp(middle, 900);

        // Pointing at a level in the list lifts its arc, and pointing at an arc marks its row
        levels.forEach(function (level) {
            if (!level.arc) return;
            const on = function () { section.classList.add("is-picking"); level.arc.classList.add("is-picked"); level.row.classList.add("is-picked"); };
            const off = function () { section.classList.remove("is-picking"); level.arc.classList.remove("is-picked"); level.row.classList.remove("is-picked"); };
            [level.row, level.arc].forEach(function (part) {
                part.addEventListener("pointerenter", on);
                part.addEventListener("pointerleave", off);
            });
            level.row.addEventListener("focus", on);
            level.row.addEventListener("blur", off);
        });
    }

    // The charts read the numbers first, then the numbers on the page climb
    drawOverTime();
    drawSeverity();
    analytics.querySelectorAll(".tile-number, .bar-count").forEach(function (number) { countUp(number, 900); });
})();
