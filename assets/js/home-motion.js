// Plays the animated covers on the home page (artwork-motion.js). They pause
// while the cover viewer is open over them (home-lightbox.js says when).
(() => {
  const gallery = document.querySelector("#gallery");
  if (!gallery || !window.artworkMotion) return;
  const viewerOpen = () => Boolean(document.querySelector("dialog.cover-viewer[open]"));
  const sync = window.artworkMotion.watchPreviews(gallery, viewerOpen);
  document.addEventListener("cover-viewer-toggle", sync);
})();
