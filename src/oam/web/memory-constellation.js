(() => {
  function svgNode(tag, attrs = {}) {
    const node = document.createElementNS("http://www.w3.org/2000/svg", tag);
    for (const [key, value] of Object.entries(attrs)) node.setAttribute(key, String(value));
    return node;
  }

/* A line joins a learned record to a source it cites. */
window.drawMemoryConstellation = (container, items, { element, msg, setAttribute, onSelect, description }) => {
  const shown = items.slice(0, 200);
  const sources = new Map();
  const edges = [];
  const memories = shown.map(item => {
    const memory = { item, edges: [] };
    for (const id of new Set((item.citations || []).map(c => c.source_id).filter(Boolean))) {
      if (!sources.has(id)) sources.set(id, { id, visible: sources.size < 100 });
      const source = sources.get(id);
      if (source.visible) edges.push({ memory, source });
    }
    return memory;
  });
  const visibleSources = [...sources.values()].filter(node => node.visible);
  const note = element("p");
  if (description) note.append(element("span", description));
  else note.append(element("span", msg("Memories shown")), ` · ${shown.length} / ${items.length} · `,
    element("span", msg("Lines connect memories to their cited sources")));
  if (visibleSources.length < sources.size) {
    note.append(" · ", element("span", msg("Sources shown")), ` · ${visibleSources.length} / ${sources.size}`);
  }
  const svg = svgNode("svg", { width: "100%", role: "group" });
  setAttribute(svg, "aria-label", msg("Memory source constellation"));
  container.replaceChildren(note, svg);

  // Settle citation neighborhoods once. A source cited by many records is shared by their springs.
  const nodes = [...memories, ...visibleSources];
  nodes.forEach((node, i) => {
    const angle = i * 2.399963;
    const radius = 22 * Math.sqrt(i);
    node.x = Math.cos(angle) * radius * 1.45;
    node.y = Math.sin(angle) * radius;
  });
  for (let step = 0; step < 55; step++) {
    for (let i = 0; i < nodes.length; i++) {
      const a = nodes[i];
      for (let j = i + 1; j < nodes.length; j++) {
        const b = nodes[j], dx = a.x - b.x, dy = a.y - b.y;
        const force = Math.min(.2, 42 / Math.max(25, dx * dx + dy * dy));
        a.x += dx * force;
        a.y += dy * force;
        b.x -= dx * force;
        b.y -= dy * force;
      }
      a.x *= .995;
      a.y *= .995;
    }
    for (const { memory, source } of edges) {
      const dx = source.x - memory.x, dy = source.y - memory.y;
      const distance = Math.hypot(dx, dy) || 1;
      const pull = .07 * (distance - 56) / distance;
      memory.x += dx * pull;
      memory.y += dy * pull;
      source.x -= dx * pull;
      source.y -= dy * pull;
    }
  }
  const xs = nodes.map(node => node.x), ys = nodes.map(node => node.y);
  const left = Math.min(0, ...xs) - 70, top = Math.min(0, ...ys) - 26;
  const width = Math.max(0, ...xs) - left + 70, height = Math.max(0, ...ys) - top + 26;
  svg.setAttribute("viewBox", `${left} ${top} ${width} ${height}`);
  for (const { memory, source } of edges) {
    const line = svgNode("line", { x1: memory.x, y1: memory.y, x2: source.x, y2: source.y, class: "citation-edge" });
    memory.edges.push(line);
    svg.append(line);
  }
  for (const source of visibleSources) {
    const dot = svgNode("circle", { cx: source.x, cy: source.y, r: 3.5, class: "citation-source" });
    const title = svgNode("title");
    title.textContent = source.id;
    dot.append(title);
    svg.append(dot);
  }
  const captions = [];
  for (const node of memories) {
    const { item, x, y } = node;
    const label = item.text || item.title || item.memory_id || item.insight_id;
    const group = svgNode("g", { role: "button", tabindex: 0, "data-memory-id": item.memory_id || item.insight_id,
      fill: item.kind === "insight" ? "var(--link-updates)" : "var(--accent)" });
    setAttribute(group, "aria-label", label);
    const title = svgNode("title");
    title.textContent = label;
    group.append(title, svgNode("circle", { cx: x, cy: y, r: 12, opacity: .18 }), svgNode("circle", { cx: x, cy: y, r: 6 }));
    // Keep a few readable captions. Every point retains its complete accessible name and tooltip.
    if (captions.length < 8 && !captions.some(pos => Math.abs(pos.x - x) < 135 && Math.abs(pos.y - y) < 25)) {
      const caption = svgNode("text", { x, y: y - 16, class: "citation-caption" });
      const text = item.title || label;
      caption.setAttribute('pointer-events', 'none');
    caption.textContent = text.length > 16 ? text.slice(0, 15) + "…" : text;
      caption.setAttribute("pointer-events", "none");
      caption.setAttribute("aria-hidden", "true");
      svg.append(caption);
      captions.push(node);
    }
    const highlight = active => {
      for (const edge of node.edges) edge.classList.toggle("active", active);
    };
    group.addEventListener("pointerenter", () => highlight(true));
    group.addEventListener("pointerleave", () => highlight(false));
    group.addEventListener("focus", () => highlight(true));
    group.addEventListener("blur", () => highlight(false));
    group.addEventListener("click", () => onSelect(item));
    group.addEventListener("keydown", event => {
      if (event.key === "Enter" || event.key === " ") {
        event.preventDefault();
        onSelect(item);
      }
    });
    svg.append(group);
  }
};

// Keep positions independent of the visible edge types so toggles, zoom and selection compose.
window.drawMemoryLinkGraph = (container, items, edges, { element, msg, setAttribute, onSelect }) => {
  const nodes = items.map((item, index) => {
    const angle = index * 2.399963;
    const radius = Math.sqrt(index) * 30;
    return { item, x: Math.cos(angle) * radius * 1.7, y: Math.sin(angle) * radius, edges: [] };
  });
  const byId = new Map(nodes.map(node => [node.item.unit_id, node]));
  const times = nodes.map(node => Date.parse(node.item.created_at)).filter(Number.isFinite);
  const oldest = Math.min(...times), newest = Math.max(...times);
  const header = element("div", undefined, "memory-link-header");
  header.append(element("span", msg("Scroll to zoom · Drag to pan · Hover for details · Click to open")));
  const legend = element("span", undefined, "memory-link-legend");
  legend.append(element("strong", msg("Indexed")));
  if (times.length) {
    const day = time => new Date(time).toISOString().slice(0, 10);
    if (newest > oldest) legend.append(element("i", undefined, "memory-link-ramp"));
    legend.append(element("span", newest === oldest ? day(oldest) : `${day(oldest)} – ${day(newest)}`));
  }
  if (times.length < nodes.length) legend.append(element("span", msg("Unknown")));
  header.append(legend);
  const svg = svgNode("svg", { width: "100%", role: "group", class: "memory-link-svg" });
  setAttribute(svg, "aria-label", msg("Memory relationship graph"));
  const xs = nodes.map(node => node.x), ys = nodes.map(node => node.y);
  const left = Math.min(0, ...xs) - 80, top = Math.min(0, ...ys) - 35;
  const width = Math.max(0, ...xs) - left + 80, height = Math.max(0, ...ys) - top + 35;
  svg.setAttribute("viewBox", `${left} ${top} ${width} ${height}`);
  const tooltip = element("p", undefined, "memory-link-tooltip");
  tooltip.hidden = true;
  container.replaceChildren(header, svg, tooltip);

  for (const edge of edges) {
    const source = byId.get(edge.source), target = byId.get(edge.target);
    if (!source || !target) continue;
    const line = svgNode("line", { x1: source.x, y1: source.y, x2: target.x, y2: target.y,
      class: "memory-link-edge", "data-kind": edge.kind });
    source.edges.push(line);
    target.edges.push(line);
    svg.append(line);
  }
  const captions = [];
  for (const node of nodes) {
    const { item, x, y } = node;
    const label = item.text || item.title || item.unit_id;
    const group = svgNode("g", { role: "button", tabindex: 0, class: "memory-link-node", "data-unit-id": item.unit_id });
    setAttribute(group, "aria-label", label);
    const time = Date.parse(item.created_at);
    const fraction = newest > oldest ? (time - oldest) / (newest - oldest) : .5;
    const fill = Number.isFinite(time) ? `color-mix(in srgb, var(--graph-old), var(--graph-new) ${100 * fraction}%)` : "var(--muted)";
    const dot = svgNode("circle", { cx: x, cy: y, r: 5, fill });
    const title = svgNode("title");
    title.textContent = label;
    group.append(dot, title);
    const caption = svgNode("text", { x, y: y - 11, class: "memory-link-caption", "aria-hidden": "true", "pointer-events": "none" });
    const text = item.title || label;
    caption.textContent = text.length > 20 ? text.slice(0, 19) + "…" : text;
    const showCaption = captions.length < 12 && captions.every(pos => Math.abs(pos.x - x) > 175 || Math.abs(pos.y - y) > 20);
    if (showCaption) captions.push(node);
    caption.toggleAttribute("hidden", !showCaption);
    const highlight = active => {
      for (const edge of node.edges) edge.classList.toggle("active", active);
      caption.toggleAttribute("hidden", !showCaption && !active);
      tooltip.hidden = !active;
      if (active) tooltip.textContent = label;
    };
    group.addEventListener("pointerenter", () => highlight(true));
    group.addEventListener("pointerleave", () => highlight(false));
    group.addEventListener("focus", () => highlight(true));
    group.addEventListener("blur", () => highlight(false));
    group.addEventListener("click", () => onSelect(item));
    group.addEventListener("keydown", event => {
      if (event.key === "Enter" || event.key === " ") {
        event.preventDefault();
        onSelect(item);
      }
    });
    svg.append(caption, group);
  }

  // Use the SVG transform so pointer coordinates account for letterboxing and current zoom.
  const box = svg.viewBox.baseVal;
  svg.addEventListener("wheel", event => {
    event.preventDefault();
    const factor = event.deltaY > 0 ? 1.15 : 1 / 1.15;
    if (box.width * factor < width / 12 || box.width * factor > width * 4) return;
    const pointer = new DOMPoint(event.clientX, event.clientY).matrixTransform(svg.getScreenCTM().inverse());
    box.x = pointer.x - (pointer.x - box.x) * factor;
    box.y = pointer.y - (pointer.y - box.y) * factor;
    box.width *= factor;
    box.height *= factor;
  }, { passive: false });
  let drag = null;
  svg.addEventListener("pointerdown", event => {
    if (event.button !== 0 || event.target.closest('[role="button"]')) return;
    drag = { id: event.pointerId, x: event.clientX, y: event.clientY };
    svg.setPointerCapture(event.pointerId);
  });
  svg.addEventListener("pointermove", event => {
    if (drag?.id !== event.pointerId) return;
    const scale = svg.getScreenCTM().a;
    box.x -= (event.clientX - drag.x) / scale;
    box.y -= (event.clientY - drag.y) / scale;
    drag.x = event.clientX;
    drag.y = event.clientY;
  });
  svg.addEventListener("lostpointercapture", () => { drag = null; });
};
})();
