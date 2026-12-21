---
title: API reference
hide:
  - navigation
  - toc
---

<div id="redoc-container">Loading the API reference... It needs JavaScript. The same document is available as <a href="../../openapi.json">openapi.json</a>.</div>

<script src="../../assets/js/redoc.standalone.js"></script>
<script>
  Redoc.init(
    "../../openapi.json",
    {
      scrollYOffset: 51,
      hideHostname: true,
      expandResponses: "200",
      requiredPropsFirst: true,
      jsonSampleExpandLevel: 3,
      theme: {
        colors: { primary: { main: "#b0443d" }, success: { main: "#4f8f3d" } },
        typography: { fontFamily: "Roboto, sans-serif", code: { fontFamily: "'Roboto Mono', monospace" } },
        sidebar: { backgroundColor: "#fafafa" },
        rightPanel: { backgroundColor: "#2b2b2b" }
      }
    },
    document.getElementById("redoc-container")
  );
</script>
