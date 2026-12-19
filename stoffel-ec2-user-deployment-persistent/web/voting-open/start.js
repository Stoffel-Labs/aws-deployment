// Admits an open-admission voting execution on an AWS stoffel-ec2-user-deployment-persistent
// mesh, via its self-service API (POST /executions with admission: "open").
//
// Like ../voting-flex/start.js, every one of the program's three seats can be a browser voter
// or a native voter, in any mix. Unlike it, nobody is chosen here: an open execution names no
// identities. Every seat goes to whichever voter joins first - a browser opening the vote link
// (../voting/index.html?admission=open, which binds the tab's own session key, no passkey) or
// a native voter running ./vote-native --any-seat (stoffel with any certificate).
// The parties wait until all three seats are bound before the tally can run.

const VOTING_PROGRAM = "voting";
const SEATS = 3;

const form = document.querySelector("#start-form");
const startButton = document.querySelector("#start-button");
const startButtonLabel = startButton.querySelector("span:first-child");
const apiUrlInput = document.querySelector("#api-url");
const apiKeyInput = document.querySelector("#api-key");
const statusState = document.querySelector("#network-state");
const statusWrap = document.querySelector(".network-state");
const resultPanel = document.querySelector("#result-panel");
const resultExecutionIdInput = document.querySelector("#result-execution-id");
const voteLinkInput = document.querySelector("#vote-link");
const nativeCommandInput = document.querySelector("#native-command");
const seatsNote = document.querySelector("#seats-note");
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

// One link for every browser voter: ?admission=open makes the voting page bind its own
// session key and take the next free seat, instead of asking for a passkey.
function voteLinkFor(executionId, endpoints) {
  const url = new URL("../voting/index.html", window.location.href);
  url.searchParams.set("execution", executionId);
  url.searchParams.set("admission", "open");
  url.searchParams.set("coordinator", endpoints.coordinator_browser);
  for (let index = 0; index < 5; index += 1) {
    url.searchParams.set(`node${index}`, endpoints[`party${index}_browser`]);
  }
  return url.toString();
}

function nativeCommandFor(executionId) {
  return `./vote-native ${executionId} <1|0> --any-seat --cert <file> --key <file>`;
}

async function startElection(apiUrl, apiKey) {
  setStatus("Submitting to the mesh");
  const submitted = await apiCall(apiUrl, apiKey, "POST", "/executions", {
    program_name: VOTING_PROGRAM,
    admission: "open",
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

function stopWatchingRounds() {
  if (!activeRoundWatch) return;
  window.clearInterval(activeRoundWatch.intervalId);
  activeRoundWatch.socket.close();
  activeRoundWatch = null;
}

// The same unauthenticated browser_round watch as ../voting/start.js. The coordinator holds
// the execution before input collection until every seat is bound, so the round tells the
// operator whether voters are still joining, voting, or done.
const ROUND_LABELS = {
  Idle: `Waiting for ${SEATS} voters to join`,
  Preprocessing: `Waiting for ${SEATS} voters to join`,
  InputMaskReservation: "Voters are joining and sealing ballots",
  InputCollection: "All seats taken - collecting ballots",
  MPCExecution: "Tallying",
  OutputDistribution: "Tallying",
};

function watchRounds(coordinatorBrowserEndpoint, executionIdHex) {
  stopWatchingRounds();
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
      stopWatchingRounds();
      return;
    }
    if (message.result === "ProgramFinished") {
      stopWatchingRounds();
      startButton.disabled = true;
      startButtonLabel.textContent = "Election succeeded";
      seatsNote.textContent = `All ${SEATS} seats voted.`;
      setStatus("Election succeeded", "ready");
      return;
    }
    const label = ROUND_LABELS[message.result];
    if (label) setStatus(label, "ready");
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
  startButton.type = "submit";
  startButton.disabled = false;
  startButtonLabel.textContent = "Start open election";
  seatsNote.textContent = `${SEATS} seats, first come, first served. The election waits until all ${SEATS} are taken.`;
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
    nativeCommandInput.value = nativeCommandFor(status.execution_id);
    if (qrCode) qrCode.makeCode(link);
    else qrCode = new QRCode(voteQrCode, { text: link, width: 180, height: 180, correctLevel: QRCode.CorrectLevel.M });
    resultPanel.hidden = false;
    setStatus(`Waiting for ${SEATS} voters to join`, "ready");

    activeApiUrl = apiUrl;
    activeApiKey = apiKey;
    activeExecutionId = status.execution_id;
    lockInStartedElection();
    watchRounds(endpoints.coordinator_browser, status.execution_id);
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
    stopWatchingRounds();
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
