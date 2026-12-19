// Admits a three-voter voting execution in which every seat can be either a browser voter
// (a registered passkey) or a native voter (an X.509 identity driving stoffel), on an AWS
// stoffel-ec2-user-deployment-persistent mesh, via its self-service API (POST /executions).
//
// ../voting-mixed/start.js fixes the split at two browsers and one native client; this page
// leaves it open, from three browsers to three native clients. The roster is the only thing
// that differs between those cases: the parties and the coordinator key every client by its
// public key, however it authenticates. Browser voters use the unchanged
// ../voting/index.html, which learns its seat from the coordinator; native voters run
// ./vote-native with their seat.

const VOTING_PROGRAM = "voting";
const SEATS = 3;
// Defaults put a native seat between two browser seats, so the first election already shows
// that a native voter need not be the last seat.
const DEFAULT_KINDS = ["browser", "native", "browser"];
const IDENTITY_PATTERN = /^[A-Za-z0-9_-]+$/;

const form = document.querySelector("#start-form");
const startButton = document.querySelector("#start-button");
const startButtonLabel = startButton.querySelector("span:first-child");
const apiUrlInput = document.querySelector("#api-url");
const apiKeyInput = document.querySelector("#api-key");
const loadVotersButton = document.querySelector("#load-voters-button");
const seatsContainer = document.querySelector("#seats");
const statusState = document.querySelector("#network-state");
const statusWrap = document.querySelector(".network-state");
const resultPanel = document.querySelector("#result-panel");
const resultExecutionIdInput = document.querySelector("#result-execution-id");
const browserResult = document.querySelector("#browser-result");
const voteLinkLabel = document.querySelector("#vote-link-label");
const voteLinkInput = document.querySelector("#vote-link");
const nativeResult = document.querySelector("#native-result");
const nativeCommandsLabel = document.querySelector("#native-commands-label");
const nativeCommandsInput = document.querySelector("#native-commands");
const qrCodeWrap = document.querySelector("#qr-code-wrap");
const voteQrCode = document.querySelector("#vote-qr-code");
const resultError = document.querySelector("#result-error");
const cancelledNote = document.querySelector("#cancelled-note");

let registeredVoters = null;
let qrCode = null;
let activeApiUrl;
let activeApiKey;
let activeExecutionId;
let activeRoundWatch = null;
let hostedConfig = null;

// One block per seat: a kind selector, plus either a passkey select (browser) or an identity
// field (native), whichever the kind calls for.
function seatBlock(seat) {
  const block = document.createElement("div");
  block.innerHTML = `
    <div class="ballot-head" style="margin-top: 34px">
      <span>Voter ${seat + 1} · seat ${seat}</span>
      <span class="range-note">browser or native</span>
    </div>
    <label class="text-field">
      <span>Client</span>
      <select data-role="kind">
        <option value="browser">Browser · registered passkey</option>
        <option value="native">Native client · stoffel</option>
      </select>
    </label>
    <label class="text-field" data-role="browser-field">
      <span>Registered passkey</span>
      <select data-role="passkey" disabled>
        <option value="">Load registered voters first</option>
      </select>
    </label>
    <label class="text-field" data-role="native-field">
      <span>Native identity in ids/pub/clients</span>
      <input data-role="identity" type="text" value="client${seat}" />
    </label>`;
  seatsContainer.appendChild(block);
  const seatControls = {
    seat,
    kind: block.querySelector('[data-role="kind"]'),
    browserField: block.querySelector('[data-role="browser-field"]'),
    passkey: block.querySelector('[data-role="passkey"]'),
    nativeField: block.querySelector('[data-role="native-field"]'),
    identity: block.querySelector('[data-role="identity"]'),
  };
  seatControls.kind.value = DEFAULT_KINDS[seat];
  seatControls.kind.addEventListener("change", () => {
    showSeatKind(seatControls);
    updateStartButtonEnabled();
  });
  seatControls.passkey.addEventListener("change", updateStartButtonEnabled);
  seatControls.identity.addEventListener("input", updateStartButtonEnabled);
  showSeatKind(seatControls);
  return seatControls;
}

function showSeatKind(seatControls) {
  const browser = seatControls.kind.value === "browser";
  seatControls.browserField.hidden = !browser;
  seatControls.nativeField.hidden = browser;
}

const seats = Array.from({ length: SEATS }, (_, seat) => seatBlock(seat));

// The identity a seat is admitted with, or "" when it has none yet.
function seatIdentity(seatControls) {
  if (seatControls.kind.value === "browser") return seatControls.passkey.value;
  const identity = seatControls.identity.value.trim();
  return IDENTITY_PATTERN.test(identity) ? identity : "";
}

// Same tab-scoped API key memory as ../voting/start.js.
const API_KEY_STORAGE_KEY = "stoffel:start:api-key";
try {
  const savedApiKey = sessionStorage.getItem(API_KEY_STORAGE_KEY);
  if (savedApiKey) apiKeyInput.value = savedApiKey;
} catch (_) {
  // Storage can be unavailable (private browsing, blocked site data).
}
apiKeyInput.addEventListener("input", () => {
  try {
    if (apiKeyInput.value) sessionStorage.setItem(API_KEY_STORAGE_KEY, apiKeyInput.value);
    else sessionStorage.removeItem(API_KEY_STORAGE_KEY);
  } catch (_) {
    // The field still works; it just won't survive a reload.
  }
});

function setupCopyButton(buttonId, input) {
  const button = document.querySelector(buttonId);
  button.addEventListener("click", async () => {
    input.select();
    try {
      await navigator.clipboard.writeText(input.value);
      button.textContent = "Copied";
      window.setTimeout(() => { button.textContent = "Copy"; }, 1500);
    } catch (_) {
      // Clipboard permission can be denied; the input is already selected as a fallback.
    }
  });
}
setupCopyButton("#copy-execution-id", resultExecutionIdInput);
setupCopyButton("#copy-link", voteLinkInput);
setupCopyButton("#copy-commands", nativeCommandsInput);

function setStatus(label, state = "") {
  statusState.textContent = label;
  statusWrap.classList.toggle("ready", state === "ready");
  statusWrap.classList.toggle("error", state === "error");
}

function showError(message) {
  resultError.textContent = message;
  resultError.hidden = false;
}

function sleep(milliseconds) {
  return new Promise((resolve) => window.setTimeout(resolve, milliseconds));
}

function hexToExecutionIdBytes(executionIdHex) {
  if (!/^[0-9a-fA-F]{64}$/.test(executionIdHex)) {
    throw new Error("execution id must be 64 hex characters");
  }
  return Array.from({ length: 32 }, (_, index) =>
    Number.parseInt(executionIdHex.slice(index * 2, index * 2 + 2), 16),
  );
}

async function apiCall(apiUrl, apiKey, method, path, body) {
  const response = await fetch(`${apiUrl.replace(/\/+$/, "")}${path}`, {
    method,
    headers: {
      "x-api-key": apiKey,
      ...(body ? { "Content-Type": "application/json" } : {}),
    },
    body: body ? JSON.stringify(body) : undefined,
  });
  const payload = await response.json().catch(() => ({}));
  if (!response.ok) {
    throw new Error(payload.error || `${method} ${path} returned HTTP ${response.status}`);
  }
  return payload;
}

// Why the current choices cannot be admitted, or null if they can.
function selectionProblem() {
  const browserSeats = seats.filter((seatControls) => seatControls.kind.value === "browser");
  if (browserSeats.length > 0 && registeredVoters === null) {
    return "Load registered voters for the browser seats.";
  }
  if (registeredVoters !== null && browserSeats.length > registeredVoters.length) {
    return `${browserSeats.length} browser seat(s) but only ${registeredVoters.length} registered ` +
      "voter(s) - register more or switch a seat to a native client.";
  }
  const identities = seats.map(seatIdentity);
  if (identities.some((identity) => identity === "")) {
    return "Choose a passkey or enter a native identity (letters, digits, - and _) for every seat.";
  }
  if (new Set(identities).size !== SEATS) {
    return "Each voter must be a different identity.";
  }
  return null;
}

function updateStartButtonEnabled() {
  const problem = selectionProblem();
  startButton.disabled = problem !== null;
  // Only complain about real conflicts; a seat that simply isn't filled in yet is obvious.
  if (problem && /different|only/.test(problem)) showError(problem);
  else resultError.hidden = true;
}

function optionLabel(client) {
  const when = new Date(client.created_at).toLocaleString();
  return client.label ? `${client.label} (${client.client_name}) · ${when}` : `${client.client_name} · ${when}`;
}

async function loadRegisteredVoters(apiUrl, apiKey) {
  setStatus("Loading registered voters");
  const { clients } = await apiCall(apiUrl, apiKey, "GET", "/client-registrations");
  registeredVoters = clients;
  for (const seatControls of seats) {
    const select = seatControls.passkey;
    select.innerHTML = "";
    select.appendChild(new Option(clients.length ? "Choose a voter…" : "No registered voters", ""));
    for (const client of clients) {
      select.appendChild(new Option(optionLabel(client), client.client_name));
    }
    select.disabled = clients.length === 0;
  }
  updateStartButtonEnabled();
  setStatus(`Loaded ${clients.length} registered voter(s)`, "ready");
}

loadVotersButton.addEventListener("click", async () => {
  const apiUrl = apiUrlInput.value.trim();
  const apiKey = apiKeyInput.value.trim();
  if (!apiUrl || !apiKey) {
    setStatus("Enter the API URL and key first", "error");
    return;
  }
  loadVotersButton.disabled = true;
  resultError.hidden = true;
  try {
    await loadRegisteredVoters(apiUrl, apiKey);
  } catch (error) {
    console.error(error);
    setStatus("Could not load registered voters", "error");
    showError(error.message);
  } finally {
    loadVotersButton.disabled = false;
  }
});

const BROWSER_ENDPOINTS = ["coordinator_browser", ...[0, 1, 2, 3, 4].map((index) => `party${index}_browser`)];

function browserEndpoints(status) {
  const endpoints = hostedConfig?.endpoints || status.endpoints || {};
  const missing = BROWSER_ENDPOINTS.filter((key) => !endpoints[key]);
  return { endpoints, missing };
}

function voteLinkFor(executionId, endpoints) {
  const url = new URL("../voting/index.html", window.location.href);
  url.searchParams.set("execution", executionId);
  url.searchParams.set("coordinator", endpoints.coordinator_browser);
  for (let index = 0; index < 5; index += 1) {
    url.searchParams.set(`node${index}`, endpoints[`party${index}_browser`]);
  }
  return url.toString();
}

function nativeCommandsFor(executionId, nativeSeats) {
  return nativeSeats
    .map(({ seat, identity }) =>
      `./vote-native ${executionId} <1|0> --client ${identity}   # voter ${seat + 1}`,
    )
    .join("\n");
}

async function startElection(apiUrl, apiKey, roster) {
  setStatus("Submitting to the mesh");
  const submitted = await apiCall(apiUrl, apiKey, "POST", "/executions", {
    program_name: VOTING_PROGRAM,
    clients: roster.map(({ seat, identity }) => ({ certificate: `${identity}.crt`, manifest_slot: seat })),
  });

  let status = submitted;
  const started = Date.now();
  while (status.status === "PREPARING" || status.status === undefined) {
    if (Date.now() - started > 180_000) throw new Error("Timed out waiting for admission");
    setStatus("Waiting for admission (PREPARING)");
    await sleep(3000);
    status = await apiCall(apiUrl, apiKey, "GET", `/executions/${submitted.execution_id}`);
  }
  if (status.status !== "RUNNING") {
    throw new Error(`Execution ended up ${status.status}${status.error ? `: ${status.error}` : ""}`);
  }
  return status;
}

function stopWatchingForProgramFinished() {
  if (!activeRoundWatch) return;
  window.clearInterval(activeRoundWatch.intervalId);
  activeRoundWatch.socket.close();
  activeRoundWatch = null;
}

// Same unauthenticated browser_round watch as ../voting/start.js. It works for an
// all-native election too, as long as the mesh has its browser listener enabled.
function watchForProgramFinished(coordinatorBrowserEndpoint, executionIdHex) {
  stopWatchingForProgramFinished();
  let nextId = 1;
  const socket = new WebSocket(`wss://${coordinatorBrowserEndpoint}`);
  const poll = () => {
    if (socket.readyState !== WebSocket.OPEN) return;
    socket.send(JSON.stringify({
      jsonrpc: "2.0",
      id: nextId++,
      method: "browser_round",
      params: [{ execution_id: hexToExecutionIdBytes(executionIdHex) }],
    }));
  };
  socket.addEventListener("open", poll);
  socket.addEventListener("message", (event) => {
    let message;
    try {
      message = JSON.parse(event.data);
    } catch (error) {
      console.error("browser_round: could not parse response", error);
      return;
    }
    if (message.error) {
      console.error("browser_round failed - stopping the round watch", message.error);
      stopWatchingForProgramFinished();
      return;
    }
    if (message.result === "ProgramFinished") {
      stopWatchingForProgramFinished();
      startButton.disabled = true;
      startButtonLabel.textContent = "Election succeeded";
      setStatus("Election succeeded", "ready");
    }
  });
  socket.addEventListener("error", (event) => console.error("browser_round watch connection error", event));
  socket.addEventListener("close", () => {
    if (activeRoundWatch && activeRoundWatch.socket === socket) {
      window.clearInterval(activeRoundWatch.intervalId);
      activeRoundWatch = null;
    }
  });
  activeRoundWatch = { socket, intervalId: window.setInterval(poll, 3000) };
}

function setFormLocked(locked) {
  apiUrlInput.disabled = locked;
  apiKeyInput.disabled = locked;
  loadVotersButton.disabled = locked;
  for (const seatControls of seats) {
    seatControls.kind.disabled = locked;
    seatControls.identity.disabled = locked;
    seatControls.passkey.disabled = locked || registeredVoters === null || registeredVoters.length === 0;
  }
}

function lockInStartedElection() {
  setFormLocked(true);
  startButton.type = "button";
  startButton.disabled = false;
  startButtonLabel.textContent = "Cancel this election";
  startButton.addEventListener("click", cancelActiveElection, { once: true });
}

function resetForNewElection() {
  setFormLocked(false);
  for (const seatControls of seats) seatControls.passkey.selectedIndex = 0;
  startButton.type = "submit";
  startButtonLabel.textContent = "Start election";
  updateStartButtonEnabled();
  activeApiUrl = undefined;
  activeApiKey = undefined;
  activeExecutionId = undefined;
  qrCode?.clear();
}

function showResult(executionId, roster, endpoints) {
  const browserSeats = roster.filter(({ kind }) => kind === "browser");
  const nativeSeats = roster.filter(({ kind }) => kind === "native");
  resultExecutionIdInput.value = executionId;

  browserResult.hidden = browserSeats.length === 0;
  qrCodeWrap.hidden = browserSeats.length === 0;
  if (browserSeats.length > 0) {
    const link = voteLinkFor(executionId, endpoints);
    const voters = browserSeats.map(({ seat }) => seat + 1).join(", ");
    voteLinkLabel.textContent = `Send this link to the browser voter(s): ${voters}`;
    voteLinkInput.value = link;
    if (qrCode) qrCode.makeCode(link);
    else qrCode = new QRCode(voteQrCode, { text: link, width: 180, height: 180, correctLevel: QRCode.CorrectLevel.M });
  }

  nativeResult.hidden = nativeSeats.length === 0;
  if (nativeSeats.length > 0) {
    nativeCommandsLabel.textContent =
      "Native voters run these in stoffel-ec2-user-deployment-persistent (1 = yes, 0 = no)";
    nativeCommandsInput.rows = nativeSeats.length;
    nativeCommandsInput.value = nativeCommandsFor(executionId, nativeSeats);
  }
  resultPanel.hidden = false;
}

form.addEventListener("submit", async (event) => {
  event.preventDefault();
  if (selectionProblem() !== null) return;
  const apiUrl = apiUrlInput.value.trim();
  const apiKey = apiKeyInput.value.trim();
  // Seat s is manifest slot s, and the parties number input clients in roster order, so seat s
  // also submits input index s; a native voter's certificate is registered for its seat.
  const roster = seats.map((seatControls) => ({
    seat: seatControls.seat,
    kind: seatControls.kind.value,
    identity: seatIdentity(seatControls),
  }));
  startButton.disabled = true;
  resultPanel.hidden = true;
  resultError.hidden = true;
  cancelledNote.hidden = true;
  try {
    const status = await startElection(apiUrl, apiKey, roster);
    const { endpoints, missing } = browserEndpoints(status);
    if (roster.some(({ kind }) => kind === "browser") && missing.length > 0) {
      throw new Error(
        `The deployment has no ${missing.join(", ")}, so browser voters cannot reach it. ` +
        "Enable browser TLS (./upload-browser-tls-cert, ./deploy), or make every seat native. " +
        `Execution ${status.execution_id} was admitted; cancel it with ./cancel-execution.`,
      );
    }
    showResult(status.execution_id, roster, endpoints);
    setStatus("Election running", "ready");

    activeApiUrl = apiUrl;
    activeApiKey = apiKey;
    activeExecutionId = status.execution_id;
    lockInStartedElection();
    if (endpoints.coordinator_browser) {
      watchForProgramFinished(endpoints.coordinator_browser, status.execution_id);
    }
  } catch (error) {
    console.error(error);
    setStatus("Could not start the election", "error");
    showError(error.message);
    startButton.disabled = false;
  }
});

async function cancelActiveElection() {
  startButton.disabled = true;
  startButtonLabel.textContent = "Cancelling…";
  resultError.hidden = true;
  try {
    await apiCall(activeApiUrl, activeApiKey, "POST", `/executions/${activeExecutionId}/cancel`);
    stopWatchingForProgramFinished();
    setStatus("Election cancelled - ready to start another", "ready");
    resultPanel.hidden = true;
    cancelledNote.hidden = false;
    resetForNewElection();
  } catch (error) {
    console.error(error);
    showError(error.message);
    startButton.disabled = false;
    startButtonLabel.textContent = "Cancel this election";
  }
}

// config.json only exists on this deployment's hosted site; see ../voting/start.js.
(async () => {
  try {
    const response = await fetch("../shared/config.json");
    if (!response.ok) return;
    hostedConfig = await response.json();
    if (hostedConfig.apiUrl && !apiUrlInput.value) {
      apiUrlInput.value = hostedConfig.apiUrl;
    }
  } catch (_) {
    // Not hosted by that deployment (or offline) - nothing to prefill.
  }
})();

updateStartButtonEnabled();
setStatus("Enter deployment details");
