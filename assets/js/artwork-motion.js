// Animated artwork (_includes/artwork-motion.html), on the project pages and
// the home page. Previews play while they are on screen, unless the visitor
// asks for reduced motion; a preview that cannot play gives way to its still
// picture (data-still). data-loop says how an animation plays: "once" stops
// on its last frame; "pingpong" and "reverse" come as videos of their own, made
// at build time (generate_image_variants.py), so they simply loop.
window.artworkMotion = (() => {
  const reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)");

  function playsOnce(element) {
    return element?.dataset.loop === "once";
  }

  function replaceWithStill(video) {
    const image = document.createElement("img");
    image.className = "artwork-motion-fallback";
    // A GIF stands in for its own video; for an MP4 its poster does.
    image.src = video.dataset.still ?? "";
    image.alt = video.getAttribute("aria-label") ?? "";
    image.width = video.width;
    image.height = video.height;
    video.replaceWith(image);
  }

  // Plays and pauses the previews in `root`; held() pauses them all (while a viewer is open).
  // Returns a function that brings them up to date, to call when held() changes.
  function watchPreviews(root, held = () => false) {
    const previews = new Set(root.querySelectorAll("video.artwork-motion"));
    const visible = new Set();

    function sync() {
      previews.forEach(video => {
        // Played once and over: it stays on its last frame.
        const finished = playsOnce(video) && video.ended;
        if (visible.has(video) && !reducedMotion.matches && !held() && !finished) {
          video.play().catch(error => {
            if (error.name !== "NotAllowedError" && error.name !== "AbortError") {
              console.error("Could not play animated artwork preview.", error);
              fail(video);
            }
          });
        } else {
          video.pause();
        }
      });
    }

    function fail(video) {
      if (!previews.delete(video)) return;
      visible.delete(video);
      replaceWithStill(video);
    }

    previews.forEach(video => {
      video.addEventListener("error", () => fail(video), { once: true });
      // The <source> elements report their own errors; the last one failing means nothing plays.
      video.querySelector("source:last-of-type")?.addEventListener("error", () => fail(video), { once: true });
    });

    if ("IntersectionObserver" in window) {
      const observer = new IntersectionObserver(entries => {
        entries.forEach(entry => {
          if (entry.isIntersecting) visible.add(entry.target);
          else visible.delete(entry.target);
        });
        sync();
      }, { rootMargin: "100px", threshold: 0.1 });
      previews.forEach(video => observer.observe(video));
    } else {
      previews.forEach(video => visible.add(video));
      sync();
    }
    reducedMotion.addEventListener("change", sync);
    return sync;
  }

  // The large video for a viewer, from the link's data-lightbox-video and
  // data-lightbox-mp4; onFail runs if it cannot play.
  function viewerVideo(link, onFail) {
    const video = document.createElement("video");
    video.autoplay = true;
    video.loop = !playsOnce(link);
    video.muted = true;
    video.playsInline = true;
    video.setAttribute("aria-label", link.getAttribute("aria-label") ?? "");
    video.poster = link.querySelector("video")?.poster ?? "";
    [[link.dataset.lightboxVideo, "video/webm"], [link.dataset.lightboxMp4, "video/mp4"]].forEach(([src, type]) => {
      const source = document.createElement("source");
      source.src = src;
      source.type = type;
      video.append(source);
    });
    let failed = false;
    const fail = () => {
      if (failed) return;
      failed = true;
      onFail();
    };
    video.addEventListener("error", fail, { once: true });
    video.lastElementChild.addEventListener("error", fail, { once: true });
    video.play().catch(error => {
      if (error.name !== "NotAllowedError" && error.name !== "AbortError") {
        console.error("Could not play animated artwork.", error);
        fail();
      }
    });
    return video;
  }

  // What a viewer flies out of: an animation's <video> holds a fallback <img>, so the video first.
  function thumbnailOf(link) {
    return link?.querySelector(":scope > video") ?? link?.querySelector("img");
  }

  // Stops a viewer's video and lets go of its download.
  function stop(video) {
    video.pause();
    video.removeAttribute("src");
    video.replaceChildren();
  }

  return { watchPreviews, viewerVideo, thumbnailOf, stop };
})();
