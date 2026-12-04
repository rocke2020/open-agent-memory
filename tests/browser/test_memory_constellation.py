"""Exercise source membership, navigation and bounds in real Chrome."""

from test_inspector_languages import inspector_browser as inspector_browser


def test_memory_constellation(inspector_browser):
    browser, url = inspector_browser
    context = browser.new_context()
    page = context.new_page()
    try:
        page.goto(url)
        result = page.evaluate("""() => {
          const container = document.createElement('div');
          document.body.replaceChildren(container);
          const selected = [];
          const element = (tag, text) => {
            const node = document.createElement(tag);
            node.textContent = text?.key || text || '';
            return node;
          };
          const items = Array.from({length: 201}, (_, i) => ({
            memory_id: `m${i}`, unit_id: `u${i}`, kind: 'fact', text: `Memory ${i}`,
            citations: [{source_id: 'shared-prefix-long-source-A'},
              {source_id: 'shared-prefix-long-source-A'}]
          }));
          window.drawMemoryConstellation(container, items, {
            element, msg: key => ({key}),
            setAttribute: (n, k, v) => n.setAttribute(k, v?.key || v),
            onSelect: item => selected.push(item.memory_id)
          });
          const svg = container.querySelector('svg');
          const box = svg.viewBox.baseVal;
          const circles = [...svg.querySelectorAll('circle')];
          const bounded = circles.every(c => {
            const x = +c.getAttribute('cx'), y = +c.getAttribute('cy');
            return x - 11 >= box.x && x + 11 <= box.x + box.width &&
              y - 11 >= box.y && y + 11 <= box.y + box.height;
          });
          window.constellationSelected = selected;
          return {bounded, edges: svg.querySelectorAll('line').length,
            nodes: svg.querySelectorAll('[role=button]').length, text: container.textContent};
        }""")
        assert result["bounded"]
        assert result["edges"] == 200
        assert result["nodes"] == 200
        assert "200 / 201" in result["text"]
        assert "[object Object]" not in result["text"]
        node = page.get_by_role("button", name="Memory 0", exact=True)
        node.click()
        node.focus()
        page.keyboard.press("Enter")
        page.keyboard.press("Space")
        assert page.evaluate("window.constellationSelected") == ["m0"] * 3
    finally:
        context.close()


def test_memory_link_graph(inspector_browser):
    browser, url = inspector_browser
    context = browser.new_context()
    try:
        page = context.new_page()
        page.goto(url)
        page.evaluate("""() => {
          const c = document.createElement('div'); document.body.replaceChildren(c);
          window.linkSelected = [];
          drawMemoryLinkGraph(c, ['a','b','isolated'].map(unit_id => ({unit_id, text: unit_id})),
            [{source:'a', target:'b', kind:'semantic'},
             {source:'a', target:'missing', kind:'entity'}], {
            element: (tag, text) => Object.assign(document.createElement(tag),
              {textContent:text || ''}),
            msg: x => x, setAttribute: (n,k,v) => n.setAttribute(k,v),
            onSelect: item => window.linkSelected.push(item.unit_id)});
        }""")
        assert page.locator(".memory-link-edge").count() == 1
        assert page.locator(".memory-link-node").count() == 3
        node = page.get_by_role("button", name="a", exact=True)
        node.locator("circle").hover()
        assert page.locator(".memory-link-edge.active").count() == 1
        node.locator("circle").click()
        node.focus()
        page.keyboard.press("Enter")
        assert page.evaluate("window.linkSelected") == ["a", "a"]
        svg = page.locator(".memory-link-svg")
        before = svg.get_attribute("viewBox")
        svg.hover()
        page.mouse.wheel(0, -150)
        assert svg.get_attribute("viewBox") != before
        before_pan = svg.get_attribute("viewBox")
        bounds = svg.bounding_box()
        page.mouse.move(bounds["x"] + 10, bounds["y"] + 10)
        page.mouse.down()
        page.mouse.move(bounds["x"] + 60, bounds["y"] + 40)
        page.mouse.up()
        assert svg.get_attribute("viewBox") != before_pan
    finally:
        context.close()
