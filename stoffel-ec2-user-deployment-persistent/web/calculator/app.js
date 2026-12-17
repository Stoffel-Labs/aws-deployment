import { StoffelBrowserClient, loadNodePublicKeys } from "../shared/stoffel-browser-client.js";

const DEFAULT_EXECUTION = "0000000000000000000000000000000000000000000000000000000000000001";
const PARTY_COUNT = 5;
const THRESHOLD = 1;
const INPUT_COUNT = 3;
const SYMBOLS = ["+", "−", "×", "÷"];
const I64 = Object.freeze({ kind: "signed_integer", bit_length: 64 });

const form = document.querySelector("#calculator");
const computeButton = document.querySelector("#compute");
const networkState = document.querySelector("#network-state");
const networkWrap = document.querySelector(".network-state");
const resultElement = document.querySelector("#result");
const resultProof = document.querySelector("#result-proof");
const formNote = document.querySelector("#form-note");
const operand = document.querySelector("#operand");
const operandLabel = document.querySelector("#operand-label");
const peerLabel = document.querySelector("#peer-label");
const peerState = document.querySelector("#peer-state");
const clientRole = document.querySelector("#client-role");
const unlockButton = document.querySelector("#unlock-identity");
const operators = document.querySelector(".operators");
const operationInputs = Array.from(document.querySelectorAll('input[name="operation"]'));
const terminals = [document.querySelector("#terminal-a"), document.querySelector("#terminal-b")];
const routeValues = [document.querySelector("#route-a"), document.querySelector("#route-b")];
const terminalStates = [document.querySelector("#terminal-a-state"), document.querySelector("#terminal-b-state")];

let client;
let executionId;
let clientSlot;
let inputIndices;

function localEndpoint(port) {
  const protocol = window.location.protocol === "https:" ? "wss:" : "ws:";
  return `${protocol}//${window.location.hostname}:${port}`;
}

// AWS mode: start.html hands off ?coordinator=<host:port>&node0=<host:port>...&node4=<host:port>
// (the *_browser endpoints from the hosted config.json) via the link it builds. Those are always
// TLS, so wss: is forced regardless of window.location.protocol - same as voting's app.js.
// Local mode (the default) is unchanged: every node lives on window.location.hostname at a
// fixed port, matching examples/calculator/compose.yaml.
function resolveEndpoints() {
  const params = new URLSearchParams(window.location.search);
  const coordinatorParam = params.get("coordinator");
  const nodeParams = [0, 1, 2, 3, 4].map((index) => params.get(`node${index}`));
  if (coordinatorParam && nodeParams.every(Boolean)) {
    return {
      coordinator: `wss://${coordinatorParam}`,
      nodes: nodeParams.map((hostPort) => `wss://${hostPort}`),
    };
  }
  return {
    coordinator: localEndpoint(31416),
    nodes: [17180, 17181, 17182, 17183, 17184].map((port) => localEndpoint(port)),
  };
}

function setNetwork(label, state = "") {
  networkState.textContent = label;
  networkWrap.classList.toggle("ready", state === "ready");
  networkWrap.classList.toggle("error", state === "error");
}

function setLedger(name, state, label) {
  const item = document.querySelector(`[data-step="${name}"]`);
  item.classList.toggle("active", state === "active");
  item.classList.toggle("done", state === "done");
  item.querySelector("em").textContent = label;
}

function clientName(slot) {
  return slot === 0 ? "A" : "B";
}

function renderRole(slot) {
  const own = clientName(slot);
  const peer = clientName(1 - slot);
  clientRole.textContent = `Client ${own} · ${slot === 0 ? "left" : "right"} operand`;
  operandLabel.textContent = `Your private operand ${own}`;
  peerLabel.textContent = `Client ${peer}'s sealed operand`;
  operand.min = slot === 0 ? "0" : "1";
  operand.value = slot === 0 ? "47" : "5";
  form.classList.toggle("client-b", slot === 1);
  operators.classList.toggle("peer-owned", slot === 1);
  if (slot === 1) operationInputs.forEach((input) => {
    input.checked = false;
    input.disabled = true;
  });
  terminals[slot].classList.add("you");
  terminalStates[slot].textContent = "this tab";
  terminalStates[1 - slot].textContent = "waiting";
  updateRoute();
}

function renderPeerProgress(status) {
  const ownReady = status.own_input_submitted;
  const peerReady = status.submitted_clients >= status.total_clients || status.submitted_clients > (ownReady ? 1 : 0);
  terminalStates[clientSlot].textContent = ownReady ? "sealed" : "this tab";
  terminalStates[1 - clientSlot].textContent = peerReady ? "sealed" : "waiting";
  terminals[1 - clientSlot].classList.toggle("ready", peerReady);
  peerState.textContent = peerReady ? "private input received" : "waiting for input";
  setLedger(
    "rendezvous",
    status.submitted_clients >= status.total_clients ? "done" : "active",
    `${status.submitted_clients} / ${status.total_clients}`,
  );
}

function lockInputs() {
  operand.disabled = true;
  operationInputs.forEach((input) => { input.disabled = true; });
}

async function unlockIdentity() {
  unlockButton.disabled = true;
  setNetwork("Connecting to the calculator");
  const endpoints = resolveEndpoints();
  client = new StoffelBrowserClient({
    executionId,
    coordinatorUrl: endpoints.coordinator,
    partyUrls: endpoints.nodes,
    parties: PARTY_COUNT,
    threshold: THRESHOLD,
    nodePublicKeys: await loadNodePublicKeys(),
    // Same tradeoff as voting: reconnecting across a tab close/reload matters more here
    // than the tighter memory-only exposure bound.
    persistence: "indexeddb",
  });
  await client.connect({ onWaiting: () => setNetwork("Waiting for MPC services") });

  setNetwork("Unlock with your device");
  await client.bind();

  const status = await client.executionStatus();
  const indices = status.input_indices.join(",");
  const isClientA = status.total_inputs === INPUT_COUNT && indices === "0,1";
  const isClientB = status.total_inputs === INPUT_COUNT && indices === "2";
  if (!isClientA && !isClientB) throw new Error("This identity is not assigned to the calculator");
  clientSlot = isClientA ? 0 : 1;
  inputIndices = status.input_indices;
  renderRole(clientSlot);
  renderPeerProgress(status);
  setLedger("identity", "done", `Client ${clientName(clientSlot)}`);
  setNetwork(`Client ${clientName(clientSlot)} ready`, "ready");

  if (status.own_input_submitted) {
    // Returning after already submitting (e.g. closed this tab/browser and came back) - the
    // clear operand isn't kept anywhere, so just resume waiting for the joint result.
    lockInputs();
    routeValues[clientSlot].textContent = "sealed";
    terminals[clientSlot].classList.add("ready");
    computeButton.querySelector("span:first-child").textContent = "Waiting for both browsers";
    resultProof.textContent = "Your operand is already sealed - waiting for the other browser";
    await waitForResultAndShow();
    return;
  }

  // In the background, as in voting: sealing then only waits until both have joined.
  client
    .reserveInputs(inputIndices[0], inputIndices.length)
    .catch((error) => console.warn("could not reserve yet", error));

  operand.disabled = false;
  computeButton.disabled = false;
}

async function boot() {
  executionId = new URLSearchParams(window.location.search).get("execution") || DEFAULT_EXECUTION;
  setNetwork("Ready to unlock");
}

async function sealInputs(value, operation) {
  setLedger("masks", "active", "reserving");
  const clearInputs = clientSlot === 0 ? [value, operation] : [value];
  const typedInputs = clearInputs.map((input) => ({
    share_type: I64,
    value: { kind: "signed_integer", value: BigInt(input) },
  }));
  await client.submitInputs(inputIndices[0], typedInputs, {
    onWaiting: (label) => setNetwork(label),
  });
  setLedger("masks", "done", "shares combined");
  routeValues[clientSlot].textContent = "sealed";
  terminals[clientSlot].classList.add("ready");
}

/** Shared by a fresh submission and a returning, already-submitted client (see
 * unlockIdentity) - waits for both clients, decrypts the result, renders it, and clears the
 * persisted session now that this execution has reached a terminal state for this tab. */
async function waitForResultAndShow() {
  setLedger("rendezvous", "active", "waiting for peer");
  await pollUntilAllSubmitted();

  setLedger("output", "active", "calculating");
  const outputs = await client.getOutputs([I64], { onWaiting: (label) => setNetwork(label) });
  if (outputs[0]?.kind !== "signed_integer") throw new Error("Calculator returned an unexpected output type");
  setLedger("output", "done", "decrypted in both tabs");

  resultElement.textContent = outputs[0].value.toString();
  resultProof.textContent = "Both clients reconstructed the same MPC-selected result";
  setNetwork("Joint calculation complete", "ready");
  computeButton.querySelector("span:first-child").textContent = "Calculation complete";
  formNote.textContent = "The selected operation ran inside MPC. Start a new calculation for another execution.";

  // Best-effort, as in voting: a storage error here shouldn't hide the result already shown.
  try {
    await client.identity.forget(executionId);
  } catch (cleanupError) {
    console.error("failed to clear the persisted session after calculating", cleanupError);
  }
}

async function pollUntilAllSubmitted() {
  for (;;) {
    const status = await client.executionStatus();
    renderPeerProgress(status);
    if (status.submitted_clients >= status.total_clients) return;
    setNetwork("Waiting for the other browser");
    await new Promise((resolve) => setTimeout(resolve, 700));
  }
}

function selectedOperation() {
  return Number(new FormData(form).get("operation"));
}

function updateRoute() {
  const operation = selectedOperation();
  if (clientSlot !== undefined) routeValues[clientSlot].textContent = operand.value || "?";
  document.querySelector(".rendezvous-mark").textContent = clientSlot === 1 ? "?" : SYMBOLS[operation];
}

form.addEventListener("input", updateRoute);

unlockButton.addEventListener("click", async () => {
  try {
    await unlockIdentity();
  } catch (error) {
    console.error(error);
    unlockButton.disabled = false;
    setNetwork("Identity or services unavailable", "error");
    resultProof.textContent = error.message;
  }
});

form.addEventListener("submit", async (event) => {
  event.preventDefault();
  if (!form.reportValidity()) return;
  const value = Number(new FormData(form).get("operand"));
  const operation = selectedOperation();
  computeButton.disabled = true;
  lockInputs();
  computeButton.querySelector("span:first-child").textContent = "Waiting for both browsers";
  resultElement.textContent = "···";
  resultProof.textContent = "Your clear value remains inside this tab";
  try {
    await sealInputs(value, operation);
    await waitForResultAndShow();
  } catch (error) {
    console.error(error);
    setNetwork("Calculation stopped", "error");
    resultElement.textContent = "—";
    resultProof.textContent = error.message;
    computeButton.disabled = false;
    operand.disabled = false;
    if (clientSlot === 0) operationInputs.forEach((input) => { input.disabled = false; });
    computeButton.querySelector("span:first-child").textContent = "Try again";
  }
});

computeButton.disabled = true;
updateRoute();
boot().catch((error) => {
  console.error(error);
  setNetwork("Setup failed", "error");
  resultProof.textContent = error.message;
});
