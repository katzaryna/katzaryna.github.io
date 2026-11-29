// About and Clients open as full-screen dialogs; #about and #clients link straight to them.
// Also: copying the email address, and every copy-link button on the site
// ([data-copy-page-link], in these dialogs and the artwork viewers), which
// copies the current address, #about, #clients or #an-artwork included.

async function copyText(text) {
  if (navigator.clipboard?.writeText) {
    await navigator.clipboard.writeText(text);
    return;
  }
  const input = document.createElement("textarea");
  input.value = text;
  input.style.position = "fixed";
  input.style.opacity = "0";
  document.body.append(input);
  input.select();
  const copied = document.execCommand("copy");
  input.remove();
  if (!copied) throw new Error("Clipboard copy command failed");
}

document.addEventListener("click", async event => {
  const button = event.target.closest("[data-copy-page-link]");
  if (!button) return;
  const status = button.nextElementSibling?.matches(".share-link-status") ? button.nextElementSibling : null;
  try {
    await copyText(location.href);
    if (status) status.textContent = "Link copied";
  } catch (error) {
    console.error("Could not copy the link.", error);
    if (status) status.textContent = "Could not copy";
  }
  if (status) {
    window.clearTimeout(status.hideTimer);
    status.hideTimer = window.setTimeout(() => { status.textContent = ""; }, 2000);
  }
});
const dialogTriggers = document.querySelectorAll("[data-open-dialog]");

function openInfoDialog(dialog) {
  if (!dialog || dialog.open) return;
  dialog.showModal();
  // The dialog itself takes focus (keys scroll it), without scrolling: focusing
  // the text made phones scroll it to the middle, past the photo.
  dialog.focus({ preventScroll: true });
  dialog.scrollTop = 0;
  requestAnimationFrame(() => { dialog.scrollTop = 0; });
  const hash = `#${dialog.id.replace(/-dialog$/, "")}`;
  if (location.hash !== hash) history.replaceState(null, "", hash);
}

dialogTriggers.forEach(trigger => {
  const dialog = document.getElementById(trigger.dataset.openDialog);
  trigger.addEventListener("click", () => openInfoDialog(dialog));
});

document.querySelectorAll(".info-dialog").forEach(dialog => {
  dialog.querySelector("[data-close-dialog]")?.addEventListener("click", () => dialog.close());
  dialog.addEventListener("close", () => {
    if (location.hash === `#${dialog.id.replace(/-dialog$/, "")}`) {
      history.replaceState(null, "", location.pathname + location.search);
    }
    document.querySelector(`[data-open-dialog="${dialog.id}"]`)?.focus();
  });
});

function openDialogFromHash() {
  const name = location.hash.slice(1);
  if (name === "about" || name === "clients") openInfoDialog(document.getElementById(`${name}-dialog`));
}
openDialogFromHash();
window.addEventListener("hashchange", openDialogFromHash);

// Email: the header icon and the envelope in About, Clients and the artwork
// viewers ([data-email-contact], some added later by the viewers' scripts).
// A click opens the email app and shows the address with a copy button.
document.addEventListener("click", event => {
  const summary = event.target.closest("[data-email-contact] > summary");
  if (!summary) return;
  const address = summary.parentElement.querySelector(".email-address");
  window.setTimeout(() => {
    window.location.href = address.href;
  }, 0);
});

document.addEventListener("click", async event => {
  const button = event.target.closest("[data-email-contact] .copy-email");
  if (!button) return;
  const status = button.parentElement.querySelector(".copy-email-status");
  try {
    await copyText(button.dataset.email);
    status.textContent = "Copied";
  } catch (error) {
    console.error("Could not copy email address.", error);
    status.textContent = "Could not copy";
  }
});
