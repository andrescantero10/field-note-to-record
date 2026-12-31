"use strict";

// The phone page. It shows what the server answers and sends the reviewer's
// taps back. It decides nothing: every rule is enforced on the server.
//
// Text from a note or from the AI is always put on the page with textContent
// (or as a text node), which shows it as plain text. Nothing in this file
// builds HTML out of text, so a note cannot make the page run anything.

const LABELS = {
  "account.name": "Account",
  "contact.name": "Contact",
  "contact.email": "Email",
  "contact.phone": "Phone",
  "task.subject": "Follow-up",
  "task.due": "Due",
  "item": "Deal item",
  "commitment": "Promise made",
};
const KINDS = {customer_stated: "customer said", observed: "you noted", commitment: "you promised"};
const STATES = {pending: "to review", confirmed: "confirmed", rejected: "rejected", not_stated: "not stated"};

const ADDRESS_KINDS = {billing: "Billing address", shipping: "Shipping address"};
const ADDRESS_PARTS = {street: "Street", city: "City", state: "State", code: "Zip", country: "Country"};

let view = null;        // {note, candidates}: what the server last sent
let products = [];      // [{id, name}] for the "pick a product" list
let selectedId = null;  // the suggestion whose words are highlighted in the note
let editingId = null;   // the suggestion being edited
let quotes = [];        // the open note's quotes, as the server sent them
let found = null;       // the customers the last search found; null: not searched yet
let foundFor = "";      // the note and account name that search belongs to
let changing = false;   // the customer is picked, but he wants to pick again
let people = null;      // the same three for the contact
let peopleFor = "";
let changingContact = false;
let addressBoxes = {};  // "billing_city" -> {row, input}; made once, so typed text survives a redraw
let addressFor = "";    // the note and customer those boxes are about
let changingAddress = false;

function byId(id) {
  return document.getElementById(id);
}

// Make an element. text is shown as plain text.
function make(tag, className, text) {
  const element = document.createElement(tag);
  if (className) element.className = className;
  if (text !== undefined) element.textContent = text;
  return element;
}

function makeButton(text, className, onClick) {
  const button = make("button", className, text);
  button.type = "button";
  button.addEventListener("click", onClick);
  return button;
}

// Show a message in the bar at the bottom. An empty text hides the bar.
function say(text) {
  byId("message").textContent = text;
  byId("message").hidden = !text;
}

// --- Talking to the server ----------------------------------------------------------

// The one place that sends a request. It always says who is acting.
async function call(method, path, body) {
  const options = {method, headers: {"X-Acting-As": byId("actor").value}};
  if (body !== undefined) {
    options.headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(body);
  }
  try {
    const response = await fetch(path, options);
    return {ok: response.ok, status: response.status, data: await response.json()};
  } catch (error) {
    return {ok: false, status: 0, data: {detail: "Could not reach the server."}};
  }
}

async function submitNote() {
  const text = byId("note-text").value;
  if (!text.trim()) {
    say("Write or dictate a note first.");
    return;
  }
  byId("submit").disabled = true;
  say("Reading the note...");
  const answer = await call("POST", "/notes", {text});
  byId("submit").disabled = false;

  if (answer.ok) {
    say("");
    show(answer.data);
  } else if (answer.status === 502) {
    // The note was saved but the AI failed. Show the note with "Try again".
    await openNote(answer.data.note_id);
    say(answer.data.detail);
  } else {
    say(answer.data.detail);
  }
}

async function openNote(noteId) {
  const answer = await call("GET", "/notes/" + noteId);
  if (answer.ok) show(answer.data);
  else say(answer.data.detail);
}

async function tryAgain() {
  byId("retry").disabled = true;
  say("Reading the note...");
  const answer = await call("POST", "/notes/" + view.note.id + "/extract");
  byId("retry").disabled = false;
  say(answer.ok ? "" : answer.data.detail);
  if (answer.ok) show(answer.data);
}

// Send one decision (confirm, reject or an edit), then show what the server
// now has. Returns nothing; a refusal is shown in the message bar.
async function decide(path, body) {
  const answer = await call("POST", path, body);
  if (!answer.ok) {
    say(answer.data.detail);
    return;
  }
  say("");
  editingId = null;
  await openNote(view.note.id);
}

async function confirmAll() {
  const answer = await call("POST", "/notes/" + view.note.id + "/confirm-all");
  if (!answer.ok) {
    say(answer.data.detail);
    return;
  }
  await openNote(view.note.id);
  const waiting = answer.data.waiting.length;
  say("Confirmed " + answer.data.confirmed.length + "."
      + (waiting ? " " + waiting + " still need their own confirm." : ""));
}

// Send the reviewed note to the CRM. The server decides whether the note is
// ready and whether this user may write it; the page only shows the answer.
async function writeToCrm() {
  byId("write-crm").disabled = true;
  say("Writing to the CRM...");
  const answer = await call("POST", "/notes/" + view.note.id + "/write");
  byId("write-crm").disabled = false;
  if (!answer.ok) {
    say(answer.data.detail);
    return;
  }
  await openNote(view.note.id);
  const kinds = answer.data.records.map((r) => r.kind + " (" + r.result + ")");
  say("Written to the CRM: " + kinds.join(", ") + ".");
}

// Look for the note's customer in the CRM. This only reads.
async function findCustomer() {
  byId("find-customer").disabled = true;
  say("Looking in the CRM...");
  const answer = await call("POST", "/notes/" + view.note.id + "/accounts/search",
                            {text: byId("customer-text").value});
  byId("find-customer").disabled = false;
  say(answer.ok ? "" : answer.data.detail);
  if (!answer.ok) return;
  found = answer.data.accounts;
  draw();
}

// Save which customer the note is about. crmId null: a new one. Called only
// when a person taps a button; the page never picks, not even a single match.
async function pickCustomer(crmId) {
  const answer = await call("POST", "/notes/" + view.note.id + "/account", {crm_id: crmId});
  if (!answer.ok) {
    say(answer.data.detail);
    return;
  }
  say("");
  changing = false;
  await openNote(view.note.id);
}

// The same two steps for the contact.
async function findContact() {
  byId("find-contact").disabled = true;
  say("Looking in the CRM...");
  const answer = await call("POST", "/notes/" + view.note.id + "/contacts/search",
                            {text: byId("contact-text").value});
  byId("find-contact").disabled = false;
  say(answer.ok ? "" : answer.data.detail);
  if (!answer.ok) return;
  people = answer.data.contacts;
  draw();
}

async function pickContact(crmId) {
  const answer = await call("POST", "/notes/" + view.note.id + "/contact", {crm_id: crmId});
  if (!answer.ok) {
    say(answer.data.detail);
    return;
  }
  say("");
  changingContact = false;
  await openNote(view.note.id);
}

// Read which addresses the customer already has. This only reads.
async function lookAtAddress() {
  const noteId = view.note.id;
  const answer = await call("POST", "/notes/" + noteId + "/address/look");
  if (view === null || view.note.id !== noteId) return;  // he opened another note meanwhile
  if (!answer.ok) {
    say(answer.data.detail);
    return;
  }
  await openNote(noteId);
}

// Save what he typed. skip: he does not have the rest yet. Called only when he
// taps one of the two buttons.
async function saveAddress(skip) {
  const parts = {};
  for (const name of view.address.missing) {
    const text = addressBoxes[name].input.value.trim();
    if (text) parts[name] = text;
  }
  const answer = await call("POST", "/notes/" + view.note.id + "/address", {parts, skip});
  if (!answer.ok) {
    say(answer.data.detail);
    return;
  }
  say("");
  changingAddress = false;
  await openNote(view.note.id);
}

// The quotes of a written note. Every figure in them comes from the server's
// pricing engine; the page only shows the text it receives.
async function loadQuotes() {
  const answer = await call("GET", "/notes/" + view.note.id + "/quotes");
  quotes = answer.ok ? answer.data.quotes : [];
  drawQuotes();
}

async function draftQuote() {
  const discount = byId("discount").value.trim() || "0";
  byId("draft-quote").disabled = true;
  const answer = await call("POST", "/notes/" + view.note.id + "/quote", {discount});
  byId("draft-quote").disabled = false;
  if (!answer.ok) {
    say(answer.status === 422 ? "Type the discount as dollars, like 500 or 500.00." : answer.data.detail);
    return;
  }
  say("Quote " + answer.data.id
      + (answer.data.state === "validated" ? " drafted and checked." : " failed its check. Do not use it."));
  await loadQuotes();
}

// "45582.50" -> "$45,582.50". Only adds commas to the text; no arithmetic,
// so the figure shown is exactly the one the server sent.
function money(text) {
  const [whole, cents] = text.split(".");
  return "$" + whole.replace(/\B(?=(\d{3})+(?!\d))/g, ",") + (cents === undefined ? "" : "." + cents);
}

function totalRow(label, value, className) {
  const tr = make("tr", className);
  tr.append(make("td", "", label), make("td", "num", value));
  return tr;
}

// The result of the independent check, in words.
function drawCheck(q) {
  if (q.state === "failed") {
    const box = make("div", "check bad", "Failed its check. Do not use this quote.");
    for (const p of q.check.problems) {
      box.append(make("div", "", p.field + ": quote says " + p.stored + ", should be " + p.expected));
    }
    return box;
  }
  if (q.check === null) return make("div", "check bad", "Not checked. Draft a new quote.");
  return make("div", "check good", "Checked: every figure was recalculated separately and matches.");
}

function drawQuotes() {
  const box = byId("quotes");
  box.replaceChildren(...quotes.slice().reverse().map((q) => {
    const r = q.record;
    const card = make("div", "quote");
    card.append(make("div", "label", "Quote " + q.id + " (" + q.state + "), priced on " + r.priced_on));
    card.append(drawCheck(q));
    // One block per line, stacked so it fits a phone without sideways scrolling.
    for (const line of r.lines) {
      const block = make("div", "qline");
      const top = make("div", "qtop");
      top.append(make("span", "", line.quantity + " × " + line.product_id),
                 make("span", "num", money(line.line_total)));
      block.append(top, make("div", "reason", line.name),
                   make("div", "reason", money(line.unit_price) + " each, tax " + money(line.tax)));
      card.append(block);
    }
    const table = make("table");
    table.append(totalRow("Before tax", money(r.total_before_tax)));
    table.append(totalRow("Tax", money(r.total_tax)));
    table.append(totalRow("Subtotal", money(r.subtotal)));
    table.append(totalRow("Discount", "- " + money(r.discount)));
    table.append(totalRow("Grand total", money(r.grand_total), "grand"));
    card.append(table);
    if (r.has_discount && q.state === "validated") {
      card.append(make("div", "reason", "Has a discount: releasing it will need the owner's approval."));
    }
    return card;
  }));
}

// --- Drawing ---------------------------------------------------------------------------

function show(data) {
  view = data;
  // Keep the note's number in the address, so reloading the page reopens it.
  history.replaceState(null, "", "#note=" + data.note.id);
  byId("write").hidden = true;
  byId("review").hidden = false;
  quotes = [];
  draw();
  if (data.note.locked) loadQuotes();
}

function newNote() {
  view = null;
  selectedId = null;
  editingId = null;
  history.replaceState(null, "", location.pathname);
  byId("note-text").value = "";
  byId("review").hidden = true;
  byId("write").hidden = false;
  say("");
}

function draw() {
  byId("review-title").textContent =
    "Note " + view.note.id + " by " + view.note.author
    + (view.note.locked ? " (written to the CRM, locked)" : "");
  drawNote();
  byId("retry").hidden = view.candidates.length > 0 || view.note.locked;
  byId("confirm-all").hidden =
    view.note.locked || !view.candidates.some((c) => c.state === "pending");
  drawCustomer();
  drawContact();
  drawAddress();
  // Offered once nothing is left to review, the customer and the contact are
  // picked, and a deal has its addresses settled. The server still checks everything.
  byId("write-crm").hidden = view.note.locked || view.candidates.length === 0
    || view.candidates.some((c) => c.state === "pending")
    || (confirmed("account.name") !== null && (view.account_choice === null || changing))
    || (confirmed("contact.name") !== null && (view.contact_choice === null || changingContact))
    || (hasDeal() && (view.address === null || !view.address.decided || changingAddress));
  byId("quote-area").hidden = !view.note.locked;
  drawQuotes();
  byId("candidates").replaceChildren(...view.candidates.map(drawCandidate));
}

// The confirmed value of a field, or null if it is not confirmed.
function confirmed(field) {
  const c = view.candidates.find((c) => c.name === field && c.state === "confirmed");
  return c ? c.value : null;
}

// The city tells two sites of one company apart.
function withCity(account) {
  return account.name + (account.city ? " - " + account.city : "");
}

// Which customer the note is about: the one picked, or a search to pick from.
function drawCustomer() {
  const name = confirmed("account.name");
  byId("customer-area").hidden = view.note.locked || name === null;
  if (byId("customer-area").hidden) return;

  // Another note, or another name: the old search does not count.
  const key = view.note.id + " " + name;
  if (key !== foundFor) {
    foundFor = key;
    found = null;
    changing = false;
    byId("customer-text").value = name;
  }

  const choice = view.account_choice;
  const picked = choice !== null && !changing;
  byId("customer-search").hidden = picked;
  const box = byId("customer-result");
  box.replaceChildren();
  if (picked) {
    box.append(make("div", "value", withCity(choice)));
    const what = choice.created ? "Created in the CRM."
      : choice.crm_id === null ? "New customer: it will be created."
      : "Already in the CRM: what it has will not be changed.";
    box.append(make("div", "reason", what));
    if (!choice.created) {
      box.append(makeButton("Change", "", () => {
        changing = true;
        draw();
      }));
    }
    return;
  }

  if (found === null) return;
  box.append(make("p", "hint", found.length === 0
    ? "No customer with a similar name. Try another word before adding a new one."
    : "Tap the right one. Not here? Try another word before adding a new one."));
  const list = make("div", "customers");
  for (const a of found) {
    list.append(makeButton(withCity(a), "", () => pickCustomer(a.crm_id)));
  }
  list.append(makeButton("New customer: " + name, "", () => pickCustomer(null)));
  box.append(list);
}

// Which person the note is about. Asked after the customer, and once the name
// and the email are decided, because the search uses both.
function drawContact() {
  const name = confirmed("contact.name");
  const email = confirmed("contact.email");
  const undecided = view.candidates.some((c) => c.name === "contact.email" && c.state === "pending");
  byId("contact-area").hidden = view.note.locked || name === null || undecided
    || view.account_choice === null || changing;
  if (byId("contact-area").hidden) return;

  const key = JSON.stringify([view.note.id, name, email, view.account_choice.crm_id]);
  if (key !== peopleFor) {
    peopleFor = key;
    people = null;
    changingContact = false;
    byId("contact-text").value = name;
  }

  const choice = view.contact_choice;
  const picked = choice !== null && !changingContact;
  byId("contact-search").hidden = picked;
  const box = byId("contact-result");
  box.replaceChildren();
  if (picked) {
    box.append(make("div", "value", choice.name));
    if (choice.created) {
      box.append(make("div", "reason", "Created in the CRM."));
      return;
    }
    if (choice.crm_id === null) {
      box.append(make("div", "reason", "New contact: it will be created."));
    } else {
      box.append(make("div", "reason", aboutPerson(choice)));
      box.append(make("div", "reason", "Already in the CRM: the name and the company will not be changed."));
      for (const line of compared("Email", email, choice.email)) box.append(line);
      for (const line of compared("Phone", confirmed("contact.phone"), choice.phone)) box.append(line);
    }
    box.append(makeButton("Change", "", () => {
      changingContact = true;
      draw();
    }));
    return;
  }

  if (people === null) return;
  box.append(make("p", "hint", people.length === 0
    ? "Nobody with that email or a similar name. Try another word before adding a new contact."
    : "Tap the right person. Not here? Try another word before adding a new contact."));
  const list = make("div", "customers");
  for (const p of people) {
    list.append(makeButton(p.name + " - " + aboutPerson(p), "", () => pickContact(p.crm_id)));
  }
  list.append(makeButton("New contact: " + name, "", () => pickContact(null)));
  box.append(list);
}

// A confirmed product means the CRM gets a deal, and a deal needs addresses.
function hasDeal() {
  return view.candidates.some((c) => c.type === "item" && c.state === "confirmed");
}

// The two addresses: what the CRM has, and boxes for what it does not have. The
// boxes start empty: nothing from the note or the AI is ever put in them.
function drawAddress() {
  byId("address-area").hidden = view.note.locked || !hasDeal() || view.account_choice === null || changing;
  if (byId("address-area").hidden) return;

  const state = view.address;
  const key = view.note.id + " " + view.account_choice.crm_id;
  if (key !== addressFor) {
    addressFor = key;
    changingAddress = false;
    for (const name in addressBoxes) {
      addressBoxes[name].input.value = state.answer !== null && state.answer[name] || "";
    }
    if (state.missing === null) lookAtAddress();
  }

  const box = byId("address-result");
  box.replaceChildren();
  const asking = state.missing !== null && (!state.decided || changingAddress);
  byId("address-form").hidden = !asking;
  if (state.missing === null) {
    box.append(make("p", "hint", "The CRM has not been asked yet which addresses it has."));
    box.append(makeButton("Check the CRM", "", lookAtAddress));
    return;
  }
  for (const kind in ADDRESS_KINDS) {
    const inCrm = oneLine(kind, state.known);
    const typed = oneLine(kind, state.answer || {});
    if (inCrm) box.append(make("div", "reason", ADDRESS_KINDS[kind] + " in the CRM: " + inCrm));
    if (typed && !asking) box.append(make("div", "reason", ADDRESS_KINDS[kind] + ", will be added: " + typed));
  }
  if (state.missing.length === 0) {
    box.append(make("div", "reason", "Both are complete. Nothing to add."));
    return;
  }
  if (!asking) {
    if (state.skipped) {
      box.append(make("div", "warnline",
        "Not complete yet. Add the rest in the CRM before making an estimate there."));
    }
    box.append(makeButton("Change", "", () => {
      changingAddress = true;
      draw();
    }));
    return;
  }
  box.append(make("p", "hint", "Fill in what the CRM does not have. What it has will not be changed."));
  for (const name in addressBoxes) addressBoxes[name].row.hidden = !state.missing.includes(name);
  for (const kind in ADDRESS_KINDS) {
    byId(kind + "-title").hidden = !state.missing.some((name) => name.startsWith(kind));
  }
  // Copying is offered only for a whole address, never to complete half of another one.
  byId("copy-billing").hidden = Object.keys(state.known).some((name) => name.startsWith("shipping"));
}

// "1 Main St, Tampa, FL, 33602, USA": the parts there are, in one line.
function oneLine(kind, parts) {
  return Object.keys(ADDRESS_PARTS).map((part) => parts[kind + "_" + part]).filter(Boolean).join(", ");
}

// Make the ten boxes. Done once, when the page opens.
function setUpAddress() {
  const box = byId("address-boxes");
  for (const kind in ADDRESS_KINDS) {
    const title = make("div", "label", ADDRESS_KINDS[kind]);
    title.id = kind + "-title";
    box.append(title);
    if (kind === "shipping") {
      const copy = makeButton("Same as billing", "", copyBilling);
      copy.id = "copy-billing";
      box.append(copy);
    }
    for (const part in ADDRESS_PARTS) {
      const name = kind + "_" + part;
      const input = make("input");
      input.type = "text";
      input.maxLength = part === "street" ? 250 : 100;
      input.autocomplete = "off";  // the browser would offer his own address
      const row = make("label", "address-row", ADDRESS_PARTS[part]);
      row.append(input);
      box.append(row);
      addressBoxes[name] = {row, input};
    }
  }
  byId("save-address").addEventListener("click", () => saveAddress(false));
  byId("skip-address").addEventListener("click", () => saveAddress(true));
}

function copyBilling() {
  for (const part in ADDRESS_PARTS) {
    const billing = "billing_" + part;
    addressBoxes["shipping_" + part].input.value = view.address.known[billing] || addressBoxes[billing].input.value;
  }
}

// The company and the email tell two people with one name apart.
function aboutPerson(p) {
  return (p.company || "no company") + ", " + (p.email || "no email");
}

// What will happen to one detail of an existing contact. The server never
// overwrites one; this only says so. Returns no line if there is nothing to say.
function compared(label, inNote, inCrm) {
  const plain = (text) => text.toLowerCase().replace(/[\s().-]/g, "");
  if (inNote === null) return [];
  if (inCrm === null || !inCrm.trim()) {
    return [make("div", "reason", label + " " + inNote + " will be added.")];
  }
  if (label === "Email" ? inNote.trim().toLowerCase() === inCrm.trim().toLowerCase()
                        : plain(inNote) === plain(inCrm)) return [];
  return [make("div", "warnline", label + " is different: the CRM keeps " + inCrm
               + ". The note says " + inNote + ".")];
}

// Show the note, with the words of the selected suggestion highlighted.
// The server counts positions in whole characters. JavaScript counts some
// characters (an emoji, for example) as two, so the text is first split into
// whole characters.
function drawNote() {
  const box = byId("note-view");
  const selected = view.candidates.find((c) => c.id === selectedId);
  if (!selected || !selected.span) {
    box.replaceChildren(view.note.text);
    return;
  }
  const characters = Array.from(view.note.text);
  const [start, end] = selected.span;
  box.replaceChildren(
    characters.slice(0, start).join(""),
    make("mark", "", characters.slice(start, end).join("")),
    characters.slice(end).join(""),
  );
}

// The words shown for a suggestion.
function describe(c) {
  if (c.type !== "item") return c.value === null ? "not stated" : c.value;
  if (c.product_id === null) return c.quantity + " x (no product picked)";
  const product = products.find((p) => p.id === c.product_id);
  return c.quantity + " x " + c.product_id + (product ? " - " + product.name : "");
}

function drawCandidate(c) {
  const row = make("li", "candidate " + c.state);
  if (c.id === selectedId) row.classList.add("selected");
  row.addEventListener("click", (event) => {
    // A tap on a button or an input inside the row is not a tap on the row.
    if (event.target.closest("button, input, select")) return;
    selectedId = c.id;
    draw();
  });

  row.append(make("div", "label", LABELS[c.name] || c.name));
  row.append(make("div", "value", describe(c)));

  const tags = make("div", "tags");
  tags.append(make("span", "tag", STATES[c.state] || c.state));
  if (c.kind) tags.append(make("span", "tag", KINDS[c.kind] || c.kind));
  if (c.edited) tags.append(make("span", "tag", "edited"));
  if (c.state === "pending" && c.needs_individual_confirmation) {
    tags.append(make("span", "tag warn", "needs its own confirm"));
  }
  row.append(tags);

  if (c.edited && c.original.value !== null) {
    row.append(make("div", "reason", "AI suggested: " + c.original.value));
  }
  if (!c.edited) {
    for (const reason of c.original.reasons) row.append(make("div", "reason", "Check: " + reason));
  }

  if (!view.note.locked) row.append(c.id === editingId ? drawEditor(c) : drawButtons(c));
  return row;
}

function drawButtons(c) {
  const box = make("div", "buttons");
  const path = "/candidates/" + c.id;
  if (c.state === "pending" || c.state === "rejected") {
    box.append(makeButton("Confirm", "main", () => decide(path + "/confirm")));
  }
  if (c.state === "pending" || c.state === "confirmed") {
    box.append(makeButton("Reject", "", () => decide(path + "/reject")));
  }
  box.append(makeButton(c.state === "not_stated" ? "Fill in" : "Edit", "", () => {
    editingId = c.id;
    draw();
  }));
  return box;
}

function drawEditor(c) {
  const box = make("div", "editor");
  let save;

  if (c.type === "item") {
    const product = make("select");
    product.append(new Option("(pick a product)", ""));
    for (const p of products) product.append(new Option(p.id + " - " + p.name, p.id));
    product.value = c.product_id || "";
    const quantity = make("input");
    quantity.type = "number";
    quantity.min = "1";
    quantity.step = "1";
    quantity.value = c.quantity;
    box.append(product, quantity);
    save = () => {
      const body = {quantity: Number(quantity.value)};
      if (!Number.isInteger(body.quantity) || body.quantity < 1) {
        say("The quantity must be a whole number, 1 or more.");
        return;
      }
      if (product.value) body.product_id = product.value;
      decide("/candidates/" + c.id + "/item", body);
    };
  } else {
    const input = make("input");
    input.type = "text";
    input.maxLength = 500;
    input.value = c.value || "";
    box.append(input);
    save = () => decide("/candidates/" + c.id + "/value", {value: input.value});
  }

  const buttons = make("div", "buttons");
  buttons.append(
    makeButton("Save", "main", save),
    makeButton("Cancel", "", () => {
      editingId = null;
      draw();
    }),
  );
  box.append(buttons);
  return box;
}

// --- Dictation ---------------------------------------------------------------------------

// Uses the browser's own speech recognition when it has one. The browser may
// send the audio to its maker to turn it into text. Without it, the Dictate
// button stays hidden and the note is typed (or dictated with the keyboard's
// microphone key).
function setUpDictation() {
  const Recognition = window.SpeechRecognition || window.webkitSpeechRecognition;
  if (!Recognition) return;

  const recognition = new Recognition();
  recognition.lang = "en-US";
  recognition.continuous = true;
  let listening = false;

  recognition.addEventListener("result", (event) => {
    const box = byId("note-text");
    for (let i = event.resultIndex; i < event.results.length; i++) {
      if (event.results[i].isFinal) box.value += event.results[i][0].transcript.trim() + " ";
    }
  });
  recognition.addEventListener("error", (event) => say("Dictation stopped: " + event.error));
  recognition.addEventListener("end", () => {
    listening = false;
    byId("dictate").textContent = "Dictate";
  });

  byId("dictate").hidden = false;
  byId("dictate").addEventListener("click", () => {
    if (listening) {
      recognition.stop();
      return;
    }
    listening = true;
    byId("dictate").textContent = "Stop";
    say("");
    recognition.start();
  });
}

// --- Start ---------------------------------------------------------------------------------

async function start() {
  byId("submit").addEventListener("click", submitNote);
  byId("retry").addEventListener("click", tryAgain);
  byId("confirm-all").addEventListener("click", confirmAll);
  byId("write-crm").addEventListener("click", writeToCrm);
  byId("find-customer").addEventListener("click", findCustomer);
  byId("find-contact").addEventListener("click", findContact);
  byId("draft-quote").addEventListener("click", draftQuote);
  byId("new-note").addEventListener("click", newNote);
  setUpAddress();
  setUpDictation();

  const answer = await call("GET", "/products");
  if (answer.ok) products = answer.data.products;

  window.addEventListener("hashchange", openNoteInAddress);
  await openNoteInAddress();
}

// Open the note named in the address (for example "#note=3"), if there is
// one. This is what makes a reload, or a typed address, reopen a note.
async function openNoteInAddress() {
  const match = /^#note=(\d{1,15})$/.exec(location.hash);
  if (match) await openNote(match[1]);
}

start();
