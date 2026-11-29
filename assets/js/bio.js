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
  // The photo takes focus (else the dialog itself), without scrolling:
  // focusing the text made phones scroll it to the middle, past the photo.
  const photo = dialog.querySelector(".info-dialog-photo img");
  if (photo) photo.tabIndex = -1;
  (photo ?? dialog).focus({ preventScroll: true });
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
    document.querySelector(`[data-open-dialog="${dialog.id}"]`)?.focus({ preventScroll: true });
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
// Opening it opens the email app and shows the address with a copy button.
document.addEventListener("click", event => {
  const summary = event.target.closest("[data-email-contact] > summary");
  if (!summary || summary.parentElement.open) return;
  const address = summary.parentElement.querySelector(".email-address");
  window.setTimeout(() => {
    window.location.href = address.href;
  }, 0);
});

// The envelope back to its closed state: the address shown again, no status.
function resetDialogMail(mail) {
  window.clearTimeout(mail.closeTimer);
  mail.open = false;
  mail.classList.remove("is-copied");
  mail.querySelector(".copy-email-status").textContent = "";
}

document.addEventListener("click", async event => {
  const button = event.target.closest("[data-email-contact] .copy-email");
  if (!button) return;
  const status = button.parentElement.querySelector(".copy-email-status");
  let message = "Copied";
  try {
    await copyText(button.dataset.email);
  } catch (error) {
    console.error("Could not copy email address.", error);
    message = "Could not copy";
  }
  status.textContent = message;
  // In the dialogs the message takes the address's place, then the popup closes.
  const mail = button.closest(".dialog-mail");
  if (!mail) return;
  mail.classList.add("is-copied");
  window.clearTimeout(mail.closeTimer);
  mail.closeTimer = window.setTimeout(() => resetDialogMail(mail), 1200);
});

// Closing any dialog (✕, Escape or a click beside the picture) closes its envelope too.
document.addEventListener("close", event => {
  event.target.querySelectorAll?.(".dialog-mail").forEach(resetDialogMail);
}, true);

// Focus moved by the site (back to the cover or tab that opened a dialog)
// shows no ring after a tap or click; it does after the keyboard was used.
document.addEventListener("pointerdown", () => { document.documentElement.dataset.input = "pointer"; }, true);
document.addEventListener("keydown", () => { document.documentElement.dataset.input = "keyboard"; }, true);
