// Snap and Report on the ticket form. The reporter may type a few words,
// then picks a photo. The photo and the words go to the server, which has
// them read, and the form is filled in with the answer. The reporter
// still checks the form and presses Submit ticket.
(function () {
  const block = document.getElementById("snap");
  const form = document.getElementById("ticket-form");
  if (!block || !form) return;

  const finder = document.getElementById("snap-button");
  const fileInput = document.getElementById("snap-file");
  const note = document.getElementById("snap-note");
  const image = document.getElementById("snap-image");
  const finderWords = document.getElementById("snap-ask-words");
  const readAgain = document.getElementById("snap-again");
  const status = document.getElementById("snap-status");
  const result = document.getElementById("snap-result");
  const readingInput = document.getElementById("snap-reading");
  // The four boxes of the form the answer goes into, in the order they fill
  const boxes = ["title", "description", "service", "priority"].map((name) => form.querySelector(`[name=${name}]`));

  // The photo last chosen, already made smaller, kept so it can be read again with other words
  let photoInHand = null;
  // The words that went to the server with it
  let wordsLastRead = "";
  // What the last photo put in each box, so the next photo can take it out again
  const putThere = new Map();
  // Steps still to come: sentences that change while reading, boxes that fill one after the other
  let waiting = [];

  finder.addEventListener("click", () => fileInput.click());
  fileInput.addEventListener("change", () => {
    if (fileInput.files.length) choose(fileInput.files[0]);
    // Emptied so that choosing the same photo again still counts as a change
    fileInput.value = "";
  });

  // A photo can also be dragged onto the frame
  finder.addEventListener("dragover", (event) => {
    event.preventDefault();
    block.classList.add("is-over");
  });
  finder.addEventListener("dragleave", () => block.classList.remove("is-over"));
  finder.addEventListener("drop", (event) => {
    event.preventDefault();
    block.classList.remove("is-over");
    const dropped = event.dataTransfer.files[0];
    if (dropped && dropped.type.startsWith("image/")) choose(dropped);
  });

  // Words typed after the photo was read have not been read yet: offer to read both again
  note.addEventListener("input", () => {
    readAgain.hidden = !(photoInHand && note.value.trim() !== wordsLastRead);
  });
  note.addEventListener("keydown", (event) => {
    if (event.key !== "Enter") return;
    event.preventDefault();
    if (!readAgain.hidden) read();
  });
  readAgain.addEventListener("click", read);

  function say(sentence) {
    status.textContent = sentence;
  }

  // The block is in one state at a time, and the styles follow it
  function show(state) {
    block.classList.remove("is-reading", "is-done", "is-problem");
    if (state) block.classList.add(state);
  }

  function later(step, milliseconds) {
    waiting.push(setTimeout(step, milliseconds));
  }

  function forgetWhatWasWaiting() {
    waiting.forEach(clearTimeout);
    waiting = [];
  }

  // Put one value in one box and mark the box, until the reporter changes it
  function fill(box, value) {
    if (!box || value === null || value === undefined || value === "") return;
    box.value = String(value);
    putThere.set(box, box.value);
    box.classList.add("snap-filled");
    const unmark = () => box.classList.remove("snap-filled");
    box.addEventListener("input", unmark, { once: true });
    box.addEventListener("change", unmark, { once: true });
  }

  // A new photo is a new problem: what the last photo wrote goes, what the reporter typed stays
  function takeOutWhatTheLastPhotoWrote() {
    putThere.forEach((written, box) => {
      if (box.value === written) box.value = "";
      box.classList.remove("snap-filled");
    });
    putThere.clear();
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

  async function choose(photo) {
    image.src = URL.createObjectURL(photo);
    image.alt = "The photo you chose";
    image.hidden = false;
    finder.classList.add("has-photo");
    finderWords.textContent = "Choose another photo";
    photoInHand = await madeSmaller(photo);
    read();
  }

  // Send the photo in hand and the words to the server, and put the answer in the form
  async function read() {
    if (!photoInHand) return;
    forgetWhatWasWaiting();
    takeOutWhatTheLastPhotoWrote();
    // Until the answer is back, no photo goes with the form
    readingInput.value = "";
    result.hidden = true;
    readAgain.hidden = true;
    finder.disabled = true;
    show("is-reading");

    const words = note.value.trim();
    // The assistant has a name, set in config/settings.json
    const name = block.dataset.name;
    const sentences = [`${name} is looking at your photo`]
      .concat(words ? [`${name} is reading your words`] : [])
      .concat([`${name} is picking the service`, `${name} is writing the ticket`]);
    say(sentences[0]);
    sentences.slice(1).forEach((sentence, position) => later(() => say(sentence), (position + 1) * 750));

    const sent = new FormData();
    sent.append("photo", photoInHand, "photo.jpg");
    sent.append("note", words);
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

    forgetWhatWasWaiting();
    finder.disabled = false;
    wordsLastRead = words;
    // The number of the saved photo travels with the form, so the ticket gets the photo.
    // A photo that is not to be attached comes back with no number.
    readingInput.value = answer.reading || "";

    if (!answer.filled) {
      show("is-problem");
      say(answer.message || "The photo could not be read. Fill in the form yourself.");
      return;
    }
    show("is-done");
    say(answer.message);
    summarise(answer);
    // One box after the other, so the reporter sees the form being filled in
    const values = [answer.title, answer.description, answer.service, answer.severity];
    const still = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    boxes.forEach((box, position) => later(() => fill(box, values[position]), still ? 0 : position * 180));
  }

  // The short summary under the photo: which service, which team gets it, how severe, and the words that were read
  function summarise(answer) {
    const part = (name) => document.getElementById(`snap-result-${name}`);
    part("service").textContent = answer.service_name || "Pick one in the form";
    part("team-row").hidden = !answer.team;
    part("team").textContent = answer.team;
    const severity = part("severity");
    severity.className = "badge " + answer.severity;
    severity.textContent = answer.severity.charAt(0).toUpperCase() + answer.severity.slice(1);
    part("words-row").hidden = !wordsLastRead;
    part("words").textContent = wordsLastRead;
    result.hidden = false;
  }
})();
