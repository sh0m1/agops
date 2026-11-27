---
name: design-page
description: Create, revise, or verify standalone HTML pages for plans, architecture diagrams, reviews, and multi-step investigations.
metadata:
  managed-by: agops
---

# Design pages

1. Read the active workspace instructions for page location, naming, registration, and publishing.
   Use one self-contained HTML file with a `<title>` and no build step.
   Put `<meta charset="utf-8">` first in `<head>`.
2. Draw each flow as a box-and-arrow component diagram with inline SVG or Mermaid.
   Put numbered step badges on the arrows and use the same numbers in the captions.
   Give the reader controls to pan and zoom the diagrams.
3. After the last edit, render the exact file you will register or publish.
   Check for broken characters, clipped content, and overlaps among labels, badges, and boxes.
   Test pan and zoom.
4. Follow the active workspace workflow to register and publish the verified file.
   Open the hosted view when available and repeat the layout and interaction checks.
   Report local and hosted verification separately, including any checks still open.
