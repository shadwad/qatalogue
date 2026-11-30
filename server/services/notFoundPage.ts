/**
 * The page for a path the site does not have. It is standalone, so it needs no scripts or fonts from the app, and it
 * follows the saved theme the way index.html does. It never repeats the requested path.
 */
export const NOT_FOUND_HTML = `<!doctype html>
<html lang="en" class="dark">
  <head>
    <meta charset="UTF-8" />
    <meta name="viewport" content="width=device-width, initial-scale=1.0" />
    <meta name="robots" content="noindex" />
    <link rel="icon" href="/favicon.ico" sizes="48x48" />
    <link rel="icon" type="image/svg+xml" href="/qatalogue.svg" />
    <title>Page not found | Qatalogue</title>
    <script>
      (function () {
        try {
          var saved = localStorage.getItem('qatalogue-theme');
          var theme = (saved === 'light' || saved === 'dark') ? saved : (window.matchMedia('(prefers-color-scheme: light)').matches ? 'light' : 'dark');
          document.documentElement.classList.toggle('dark', theme === 'dark');
        } catch (e) {}
      })();
    </script>
    <style>
      body { margin: 0; min-height: 100dvh; display: flex; align-items: center; justify-content: center; padding: 1.5rem; box-sizing: border-box; text-align: center; font: 14px/1.6 ui-sans-serif, system-ui, sans-serif; background: #FCFBF8; color: #594F5A; }
      .dark body { background: #121214; color: #A1A1AA; }
      h1 { margin: 0 0 0.5rem; font-size: 1rem; font-weight: 600; }
      p { margin: 0; }
      a { color: inherit; text-decoration: underline; }
    </style>
  </head>
  <body>
    <main>
      <h1>Page not found</h1>
      <p>This address does not lead anywhere on Qatalogue. <a href="/">Go to the explorer</a>.</p>
    </main>
  </body>
</html>
`;
