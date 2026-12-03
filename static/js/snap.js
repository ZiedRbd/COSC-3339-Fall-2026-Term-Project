// Snap and Report on the ticket form. The reporter picks a photo, the
// server has it read, and the form is filled in with the answer. The
// reporter still checks the form and presses Submit ticket.
(function () {
  const block = document.getElementById("snap");
  const form = document.getElementById("ticket-form");
  if (!block || !form) return;

  const button = document.getElementById("snap-button");
  const fileInput = document.getElementById("snap-file");
  const note = document.getElementById("snap-note");
  const preview = document.getElementById("snap-preview");
  const image = document.getElementById("snap-image");
  const status = document.getElementById("snap-status");
  const readingInput = document.getElementById("snap-reading");
  // The four boxes of the form the answer goes into, in the order they fill
  const boxes = ["title", "description", "service", "priority"].map((name) => form.querySelector(`[name=${name}]`));

  button.addEventListener("click", () => fileInput.click());
  fileInput.addEventListener("change", () => {
    if (fileInput.files.length) readPhoto(fileInput.files[0]);
  });

  function say(sentence, kind) {
    status.textContent = sentence;
    status.className = "snap-status" + (kind ? " " + kind : "");
  }

  // Put one value in one box and mark the box, until the reporter changes it
  function fill(box, value) {
    if (!box || value === null || value === undefined || value === "") return;
    box.value = String(value);
    box.classList.add("snap-filled");
    const unmark = () => box.classList.remove("snap-filled");
    box.addEventListener("input", unmark, { once: true });
    box.addEventListener("change", unmark, { once: true });
  }

  // A phone photo is several megabytes. Sent at the size the server keeps anyway, it uploads in a moment.
  async function madeSmaller(photo) {
    try {
      const picture = await createImageBitmap(photo);
      const longestSide = Number(block.dataset.longestSide);
      const scale = Math.min(1, longestSide / Math.max(picture.width, picture.height));
      const canvas = document.createElement("canvas");
      canvas.width = Math.round(picture.width * scale);
      canvas.height = Math.round(picture.height * scale);
      canvas.getContext("2d").drawImage(picture, 0, 0, canvas.width, canvas.height);
      const smaller = await new Promise((done) => canvas.toBlob(done, "image/jpeg", 0.85));
      return smaller || photo;
    } catch (error) {
      // A browser that cannot do this sends the photo as it is, and the server makes it smaller
      return photo;
    }
  }

  async function readPhoto(photo) {
    image.src = URL.createObjectURL(photo);
    preview.hidden = false;
    block.classList.add("is-reading");
    button.disabled = true;
    say("Reading your photo");

    const sent = new FormData();
    sent.append("photo", await madeSmaller(photo), "photo.jpg");
    sent.append("note", note.value);
    let answer;
    try {
      const response = await fetch(block.dataset.url, {
        method: "POST",
        body: sent,
        headers: { "X-CSRFToken": form.querySelector("[name=csrfmiddlewaretoken]").value },
      });
      answer = await response.json();
    } catch (error) {
      answer = { filled: false, message: "The photo could not be sent. Fill in the form yourself." };
    }

    block.classList.remove("is-reading");
    button.disabled = false;
    button.textContent = "Choose another photo";
    // Emptied so that choosing the same photo again still counts as a change
    fileInput.value = "";
    // The number of the saved photo travels with the form, so the ticket gets the photo
    readingInput.value = answer.reading || "";

    if (!answer.filled) {
      say(answer.message || "The photo could not be read. Fill in the form yourself.", "is-problem");
      return;
    }
    // One box after the other, so the reporter sees the form being filled in
    const values = [answer.title, answer.description, answer.service, answer.severity];
    const still = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    boxes.forEach((box, position) => setTimeout(() => fill(box, values[position]), still ? 0 : position * 220));
    say(answer.message, "is-done");
  }
})();
