// Admits a voting execution whose three voters are two browsers and one native client, on an
// AWS stoffel-ec2-user-deployment-persistent mesh, via its self-service API (POST /executions).
//
// This is ../voting/start.js with one difference: the admission roster. Seats 0 and 1 are
// registered passkey identities (raw P-256 keys from ./materialize-registered-clients), seat 2
// is an ordinary native X.509 identity (ids/pub/clients/<name>.crt). Nothing else needs to
// know: the parties and the coordinator key every client by its public key, whichever way it
// authenticates. The browser voters use the unchanged ../voting/index.html, and the native
// voter runs ./vote-native, which drives stoffel's native client against the same
// execution.

const VOTING_PROGRAM = "voting";
const BROWSER_SEATS = 2;
const NATIVE_SEAT = 2;

const form = document.querySelector("#start-form");
const startButton = document.querySelector("#start-button");
const startButtonLabel = startButton.querySelector("span:first-child");
const apiUrlInput = document.querySelector("#api-url");
const apiKeyInput = document.querySelector("#api-key");
const loadVotersButton = document.querySelector("#load-voters-button");
const voterSelects = [document.querySelector("#voter-0"), document.querySelector("#voter-1")];
const nativeClientInput = document.querySelector("#native-client");
const statusState = document.querySelector("#network-state");
const statusWrap = document.querySelector(".network-state");
const resultPanel = document.querySelector("#result-panel");
const resultExecutionIdInput = document.querySelector("#result-execution-id");
const voteLinkInput = document.querySelector("#vote-link");
const nativeCommandInput = document.querySelector("#native-command");
const resultError = document.querySelector("#result-error");
const cancelledNote = document.querySelector("#cancelled-note");
const voteQrCode = document.querySelector("#vote-qr-code");

let qrCode = null;
let activeApiUrl;
let activeApiKey;
let activeExecutionId;
let activeRoundWatch = null;
let hostedConfig = null;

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
setupCopyButton("#copy-command", nativeCommandInput);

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

function nativeClientName() {
  return nativeClientInput.value.trim();
}

function updateStartButtonEnabled() {
  const browserVoters = voterSelects.map((select) => select.value);
  const allChosen = browserVoters.every((value) => value !== "") && nativeClientInput.validity.valid;
  const allDistinct = new Set([...browserVoters, nativeClientName()]).size === BROWSER_SEATS + 1;
  startButton.disabled = !(allChosen && allDistinct);
  if (allChosen && !allDistinct) {
    showError("Each voter must be a different identity.");
  } else {
    resultError.hidden = true;
  }
}
voterSelects.forEach((select) => select.addEventListener("change", updateStartButtonEnabled));
nativeClientInput.addEventListener("input", updateStartButtonEnabled);

function optionLabel(client) {
  const when = new Date(client.created_at).toLocaleString();
  return client.label ? `${client.label} (${client.client_name}) · ${when}` : `${client.client_name} · ${when}`;
}

// Only passkey registrations are listed here (GET /client-registrations); the native identity
// is typed in, since native identities come from ./generate-ids, not from the registration API.
async function loadRegisteredVoters(apiUrl, apiKey) {
  setStatus("Loading registered voters");
  const { clients } = await apiCall(apiUrl, apiKey, "GET", "/client-registrations");
  if (clients.length < BROWSER_SEATS) {
    throw new Error(
      `Only ${clients.length} registered-and-materialized voter(s) available - need at least ` +
      `${BROWSER_SEATS}. See ./generate-registration-link, ./materialize-registered-clients, and ./deploy.`,
    );
  }
  voterSelects.forEach((select) => {
    select.innerHTML = "";
    select.appendChild(new Option("Choose a voter…", ""));
    for (const client of clients) {
      select.appendChild(new Option(optionLabel(client), client.client_name));
    }
    select.disabled = false;
  });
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

function resolvedEndpoints(status) {
  const endpoints = hostedConfig?.endpoints || status.endpoints || {};
  const required = ["coordinator_browser", ...[0, 1, 2, 3, 4].map((index) => `party${index}_browser`)];
  const missing = required.filter((key) => !endpoints[key]);
  if (missing.length > 0) {
    throw new Error(
      `The API response is missing ${missing.join(", ")}. The mesh may not have browser TLS ` +
      "enabled yet - see ./upload-browser-tls-cert and ./deploy.",
    );
  }
  return endpoints;
}

// The browser voters use the regular voting page unchanged: it learns its seat from the
// coordinator, and its "waiting for other voters" count includes the native voter.
function voteLinkFor(executionId, endpoints) {
  const url = new URL("../voting/index.html", window.location.href);
  url.searchParams.set("execution", executionId);
  url.searchParams.set("coordinator", endpoints.coordinator_browser);
  for (let index = 0; index < 5; index += 1) {
    url.searchParams.set(`node${index}`, endpoints[`party${index}_browser`]);
  }
  return url.toString();
}

function nativeCommandFor(executionId, clientName) {
  return `./vote-native ${executionId} <1|0> --client ${clientName}`;
}

async function startElection(apiUrl, apiKey) {
  setStatus("Submitting to the mesh");
  // Seats are manifest slots of the voting program, and their order here is the order the
  // parties number input clients in: seat s submits input index s.
  const clients = [
    ...voterSelects.map((select, seat) => ({ certificate: `${select.value}.crt`, manifest_slot: seat })),
    { certificate: `${nativeClientName()}.crt`, manifest_slot: NATIVE_SEAT },
  ];
  const submitted = await apiCall(apiUrl, apiKey, "POST", "/executions", {
    program_name: VOTING_PROGRAM,
    clients,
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

// Same unauthenticated browser_round watch as ../voting/start.js: flips the page to
// "succeeded" once the coordinator reaches ProgramFinished, which needs all three ballots,
// the native one included.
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
  nativeClientInput.disabled = locked;
  voterSelects.forEach((select) => {
    select.disabled = locked || select.options.length <= 1;
  });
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
  voterSelects.forEach((select) => { select.selectedIndex = 0; });
  startButton.type = "submit";
  startButtonLabel.textContent = "Start election";
  updateStartButtonEnabled();
  activeApiUrl = undefined;
  activeApiKey = undefined;
  activeExecutionId = undefined;
  qrCode?.clear();
}

form.addEventListener("submit", async (event) => {
  event.preventDefault();
  if (!form.reportValidity()) return;
  const apiUrl = apiUrlInput.value.trim();
  const apiKey = apiKeyInput.value.trim();
  startButton.disabled = true;
  resultPanel.hidden = true;
  resultError.hidden = true;
  cancelledNote.hidden = true;
  try {
    const status = await startElection(apiUrl, apiKey);
    const endpoints = resolvedEndpoints(status);
    const link = voteLinkFor(status.execution_id, endpoints);
    resultExecutionIdInput.value = status.execution_id;
    voteLinkInput.value = link;
    nativeCommandInput.value = nativeCommandFor(status.execution_id, nativeClientName());
    if (qrCode) qrCode.makeCode(link);
    else qrCode = new QRCode(voteQrCode, { text: link, width: 180, height: 180, correctLevel: QRCode.CorrectLevel.M });
    resultPanel.hidden = false;
    setStatus("Election running", "ready");

    activeApiUrl = apiUrl;
    activeApiKey = apiKey;
    activeExecutionId = status.execution_id;
    lockInStartedElection();
    watchForProgramFinished(endpoints.coordinator_browser, status.execution_id);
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

setStatus("Enter deployment details");
