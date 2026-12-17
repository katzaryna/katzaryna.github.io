const gallery = document.querySelector(".project-works");

if (gallery) {
  const viewer = window.artworkViewer;
  const dialog = document.createElement("dialog");
  dialog.className = "lightbox";
  dialog.setAttribute("aria-label", "Enlarged artwork");
  dialog.tabIndex = -1;

  // A click on the image zooms it, so closing needs its own button.
  const closeButton = document.createElement("button");
  closeButton.className = "info-dialog-close lightbox-close";
  closeButton.type = "button";
  closeButton.setAttribute("aria-label", "Close");
  closeButton.innerHTML = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M5 5l14 14M19 5L5 19"/></svg>';
  // Copy-link button: while an artwork is open its address (#its-title) is in the URL.
  const shareControls = viewer.shareControls();
  const links = [...gallery.querySelectorAll(".lightbox-link")];
  viewer.assignAddresses(links);

  document.body.append(dialog);

  let activeLink;
  let activeVideo;
  // The previews behind the viewer pause while it is open.
  let viewing = false;
  const motion = window.artworkMotion;
  const thumbnailOf = motion.thumbnailOf;
  const syncPreviewPlayback = motion.watchPreviews(gallery, () => viewing);

  // The picture (or video) takes focus when it opens.
  function focusArtwork(content) {
    if (content.tabIndex < 0) content.tabIndex = -1;
    content.focus({ preventScroll: true });
  }

  function show(content, thumbnail) {
    dialog.classList.toggle("is-morphed", viewer.canMorph());
    viewer.morph(thumbnail, () => {
      dialog.replaceChildren(closeButton, ...shareControls, content);
      if (!dialog.open) dialog.showModal();
      focusArtwork(content);
      return content;
    });
  }

  // animate: false when an animation that failed to play is swapped for its
  // still image inside the open viewer.
  function openImage(link, animate = true) {
    const thumbnail = link.querySelector("img");
    const image = document.createElement("img");
    if (link.dataset.lightboxSrcset) {
      image.srcset = link.dataset.lightboxSrcset;
      image.sizes = "100vw";
    }
    image.src = link.dataset.still || link.href;
    image.alt = thumbnail?.alt ?? link.getAttribute("aria-label") ?? "";
    viewer.prepareImage(image, thumbnail);
    viewer.attachZoom(image);
    if (animate) {
      show(image, thumbnail);
    } else {
      dialog.replaceChildren(closeButton, ...shareControls, image);
      if (!dialog.open) dialog.showModal();
      focusArtwork(image);
    }
  }

  function openVideo(link) {
    const preview = thumbnailOf(link);
    const video = motion.viewerVideo(link, () => openImage(link, false));
    activeVideo = video;
    viewer.sizeFrom(video, preview?.width, preview?.height);
    // A click zooms an animation in, as it does a picture.
    viewer.attachZoom(video);
    show(video, preview);
  }

  function closeLightbox() {
    if (!dialog.open) return;
    viewer.morph(dialog.querySelector("img, video"), () => {
      dialog.close();
      return thumbnailOf(activeLink);
    });
  }

  function openArtwork(link) {
    if (activeVideo) {
      activeVideo.pause();
      activeVideo = null;
    }
    activeLink = link;
    viewing = true;
    syncPreviewPlayback();
    viewer.showAddress(link);
    if (link.dataset.lightboxVideo) openVideo(link);
    else openImage(link);
  }

  gallery.addEventListener("click", event => {
    const link = event.target.closest(".lightbox-link");
    if (!link) return;
    event.preventDefault();
    openArtwork(link);
  });

  // A shared link (#its-title) opens that artwork, centred on the page behind it.
  function openFromAddress() {
    const link = viewer.linkForAddress(links);
    if (!link || (dialog.open && link === activeLink)) return;
    if (!dialog.open) link.scrollIntoView({ block: "center" });
    openArtwork(link);
  }

  closeButton.addEventListener("click", closeLightbox);
  dialog.addEventListener("click", event => {
    if (event.target === dialog) closeLightbox();
  });
  document.addEventListener("keydown", event => {
    if (event.key === "Escape" && dialog.open) {
      event.preventDefault();
      closeLightbox();
    }
  });
  dialog.addEventListener("close", () => {
    if (activeVideo) {
      motion.stop(activeVideo);
      activeVideo = null;
    }
    viewer.clearAddress(activeLink);
    activeLink?.focus({ preventScroll: true });
    viewing = false;
    syncPreviewPlayback();
  });

  openFromAddress();
  window.addEventListener("hashchange", openFromAddress);
}
