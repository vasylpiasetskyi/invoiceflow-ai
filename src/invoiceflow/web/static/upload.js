// The upload form: drag and drop, the list of chosen files, and an error line when HTMX
// gets an error page back. Without this file the form still uploads the chosen files.
(() => {
  const form = document.querySelector("[data-upload]");
  if (!form) return;
  const input = form.querySelector('input[type="file"]');
  const zone = form.querySelector("[data-dropzone]");
  const chosen = form.querySelector("[data-chosen]");
  const error = document.querySelector("[data-upload-error]");

  const showChosen = () => {
    chosen.replaceChildren(
      ...Array.from(input.files, (file) => {
        const item = document.createElement("li");
        item.textContent = file.name;
        return item;
      }),
    );
  };

  input.addEventListener("change", showChosen);
  for (const type of ["dragenter", "dragover"]) {
    zone.addEventListener(type, (event) => {
      event.preventDefault();
      zone.dataset.over = "";
    });
  }
  for (const type of ["dragleave", "drop"]) {
    zone.addEventListener(type, () => delete zone.dataset.over);
  }
  zone.addEventListener("drop", (event) => {
    event.preventDefault();
    const files = new DataTransfer();
    for (const file of event.dataTransfer.files) files.items.add(file);
    input.files = files.files;
    showChosen();
  });

  const messages = {
    403: "This form has expired. Reload the page and try again.",
    413: "These files are too large together. Upload fewer at a time.",
  };
  form.addEventListener("htmx:beforeRequest", () => {
    error.hidden = true;
  });
  form.addEventListener("htmx:responseError", (event) => {
    error.textContent = messages[event.detail.xhr.status] || "The upload failed. Try again.";
    error.hidden = false;
  });
  form.addEventListener("htmx:afterRequest", (event) => {
    if (event.detail.successful) {
      form.reset();
      showChosen();
    }
  });
})();
