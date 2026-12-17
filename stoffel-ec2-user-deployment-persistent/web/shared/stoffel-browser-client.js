// The transport/orchestration layer of the shared browser client library. A consuming
// site imports only this module (and `WebauthnSession` if it wants to configure
// persistence - see below) and never touches `StoffelWasmClient`, raw WebSocket
// connections, `SignedBrowserRequest` construction, or WebCrypto calls directly at all.
//
// Scoped, for now, to the one-shot pattern voting and calculator both actually use: one
// fixed execution id per page session, inputs masked and submitted once, outputs decrypted
// once. Battleship and poker's multi-execution, turn-based pattern is a different shape
// (see the design plan's "Scope" section) and isn't supported here.

import init, { StoffelWasmClient, authenticationMessage } from "./pkg/stoffel_wasm_client.js";
import { WebauthnSession } from "./webauthn-session.js";

const textEncoder = new TextEncoder();

/** How long `bind()` waits for a party to register the execution. */
const PARTY_REGISTRATION_TIMEOUT_MS = 30_000;

let wasmInitPromise = null;
function ensureWasmInit() {
  if (!wasmInitPromise) wasmInitPromise = init();
  return wasmInitPromise;
}

function sleep(milliseconds) {
  return new Promise((resolve) => setTimeout(resolve, milliseconds));
}

/** Generic "retry until truthy or timeout" helper - identical idiom to what
 * voting/calculator/battleship's own `app.js` files already hand-roll. */
async function poll(label, action, { timeoutMs = 180_000, intervalMs = 700, onWaiting } = {}) {
  const started = Date.now();
  while (Date.now() - started < timeoutMs) {
    const value = await action();
    if (value !== null && value !== undefined && value !== false) return value;
    if (onWaiting) onWaiting(label);
    await sleep(intervalMs);
  }
  throw new Error(`Timed out while ${label.toLowerCase()}`);
}

/** Minimal id-correlated JSON-RPC-over-WebSocket client - the same shape voting/
 * calculator/battleship's own `app.js` files already hand-roll independently. */
class JsonRpcSocket {
  constructor(url) {
    this.url = url;
    this.nextId = 1;
    this.pending = new Map();
    this.socket = null;
  }

  connect() {
    return new Promise((resolve, reject) => {
      const socket = new WebSocket(this.url);
      this.socket = socket;
      socket.addEventListener("open", () => resolve(), { once: true });
      socket.addEventListener("error", () => reject(new Error(`Cannot connect to ${this.url}`)), {
        once: true,
      });
      socket.addEventListener("message", (event) => {
        const message = JSON.parse(event.data);
        const pending = this.pending.get(message.id);
        if (!pending) return;
        this.pending.delete(message.id);
        if (message.error) pending.reject(new Error(message.error.message));
        else pending.resolve(message.result);
      });
      socket.addEventListener("close", () => {
        for (const pending of this.pending.values()) pending.reject(new Error(`${this.url} closed`));
        this.pending.clear();
      });
    });
  }

  async connectWithRetry({ timeoutMs = 120_000, onWaiting } = {}) {
    const started = Date.now();
    for (;;) {
      try {
        await this.connect();
        return;
      } catch (error) {
        if (Date.now() - started >= timeoutMs) throw new Error(`Cannot connect to ${this.url}`);
        if (onWaiting) onWaiting();
        await sleep(700);
      }
    }
  }

  call(method, params) {
    const id = this.nextId++;
    return new Promise((resolve, reject) => {
      this.pending.set(id, { resolve, reject });
      this.socket.send(JSON.stringify({ jsonrpc: "2.0", id, method, params }));
    });
  }
}

function toPlain(value) {
  if (typeof value === "bigint") return Number(value);
  if (ArrayBuffer.isView(value)) return Array.from(value);
  if (Array.isArray(value)) return value.map(toPlain);
  if (value && typeof value === "object") {
    return Object.fromEntries(Object.entries(value).map(([key, entry]) => [key, toPlain(entry)]));
  }
  return value;
}

function toBytesArray(bytes) {
  return Array.from(bytes);
}

/** The nodes' public keys in the coordinator's node roster order, which sorts them by key. A
 * node's position there is also its share index, and need not match its place in `partyUrls`. */
function rosterKeys(nodePublicKeys) {
  return nodePublicKeys
    .map((key) => {
      const hex = key.toLowerCase();
      if (!/^04[0-9a-f]{128}$/.test(hex)) {
        throw new Error("a node public key must be an uncompressed P-256 point in hex");
      }
      return hex;
    })
    .sort()
    .map((hex) => Uint8Array.from(hex.match(/../g), (byte) => Number.parseInt(byte, 16)));
}

function hexToExecutionIdBytes(executionIdHex) {
  if (!/^[0-9a-fA-F]{64}$/.test(executionIdHex)) {
    throw new Error("execution id must be 64 hex characters");
  }
  return Array.from({ length: 32 }, (_, index) =>
    Number.parseInt(executionIdHex.slice(index * 2, index * 2 + 2), 16),
  );
}

/** `nodePublicKeys` from the hosted site's own config.json (see the CDK stack's
 * `_add_web_deployment`), for the constructor's option of that name. */
export async function loadNodePublicKeys() {
  const response = await fetch(new URL("./config.json", import.meta.url));
  const keys = response.ok ? (await response.json()).nodePublicKeys : undefined;
  if (!keys) throw new Error("this site's config.json does not name the nodes' public keys");
  return keys;
}

/** One server connection's worth of session state: the JSON-RPC socket plus this
 * session's role label (matches whatever key `WebauthnSession.recordBinding`/
 * `getBinding` used for it - e.g. "coordinator", "party0"). */
class BoundConnection {
  constructor(role, socket) {
    this.role = role;
    this.socket = socket;
  }
}

export class StoffelBrowserClient {
  /**
   * @param {object} options
   * @param {string} options.executionId 64-hex-character execution id
   * @param {string} options.coordinatorUrl wss:// URL
   * @param {string[]} options.partyUrls wss:// URLs, one per MPC party
   * @param {number} options.parties total party count (topology, not partyUrls.length -
   *   kept separate since a browser client only ever opens direct connections to the
   *   parties it needs to, not necessarily all of them)
   * @param {number} options.threshold
   * @param {string[]} options.nodePublicKeys every node's P-256 public key (uncompressed
   *   point, hex), in any order. Outputs count only if signed by one of these, so they must
   *   come from the site's own configuration, never from the coordinator or a URL parameter
   * @param {"memory"|"indexeddb"} [options.persistence] passed straight to
   *   `WebauthnSession` unless `options.identity` is given instead
   * @param {WebauthnSession} [options.identity] an already-constructed `WebauthnSession`,
   *   for a caller that wants to share one across multiple `StoffelBrowserClient`s or
   *   configure it beyond what `persistence` alone covers
   * @param {"pre-registered"|"open"} [options.admission] how the execution admits clients.
   *   `"pre-registered"` (the default) binds a registered passkey with one WebAuthn prompt.
   *   `"open"` binds without any prompt: the session's own ECDSA key is this client's identity,
   *   and the coordinator gives it a free one of `clientSlots` (see `browser_bind_open_identity`)
   * @param {{first: number, last: number}} [options.clientSlots] open admission only, and
   *   required there: the client slots this client can use, both included. It gets the lowest
   *   free one of them. What each slot is for is up to the program
   */
  constructor({
    executionId,
    coordinatorUrl,
    partyUrls,
    parties,
    threshold,
    nodePublicKeys,
    persistence,
    identity,
    admission = "pre-registered",
    clientSlots,
  }) {
    if (admission !== "pre-registered" && admission !== "open") {
      throw new Error(`unknown admission "${admission}" - expected "pre-registered" or "open"`);
    }
    if (admission === "open" && !clientSlots) {
      throw new Error("open admission needs clientSlots, the slots this client can use");
    }
    this.admission = admission;
    this.clientSlots = clientSlots;
    this.executionId = executionId;
    this.coordinatorUrl = coordinatorUrl;
    this.partyUrls = partyUrls;
    this.parties = parties;
    this.threshold = threshold;
    if (nodePublicKeys?.length !== parties) {
      throw new Error(`expected the public keys of ${parties} nodes, got ${nodePublicKeys?.length ?? 0}`);
    }
    this.nodePublicKeys = rosterKeys(nodePublicKeys);
    this.maskShareQuorum = 2 * threshold + 1;
    this.identity = identity ?? new WebauthnSession({ persistence });

    this.coordinator = null;
    this.partyConnections = [];
    this.wasmClient = null;
    this.wasmExecution = null;
  }

  /** Opens every configured connection (coordinator + parties) with retry. Call once,
   * before `bind()`. */
  async connect({ onWaiting } = {}) {
    this.coordinator = new JsonRpcSocket(this.coordinatorUrl);
    this.partyConnections = this.partyUrls.map((url, index) => ({
      role: `party${index}`,
      socket: new JsonRpcSocket(url),
    }));
    await Promise.all([
      this.coordinator.connectWithRetry({ onWaiting: () => onWaiting?.("coordinator") }),
      ...this.partyConnections.map((party) =>
        party.socket.connectWithRetry({ onWaiting: () => onWaiting?.(party.role) }),
      ),
    ]);
  }

  /** Runs the WebAuthn ceremony (or resumes a stored session - see `WebauthnSession`'s
   * persistence mode) and binds to every connected server. One interactive prompt at most,
   * regardless of how many parties are configured. Must be called after `connect()`. */
  async bind() {
    await ensureWasmInit();

    const executionIdBytes = hexToExecutionIdBytes(this.executionId);
    const { material, bindMethod, coordinatorParams, partyParams } =
      this.admission === "open"
        ? await this._openBindRequests(executionIdBytes)
        : await this._webauthnBindRequests(executionIdBytes);

    let coordinatorBinding = await this.identity.getBinding(this.executionId, "coordinator");
    if (!coordinatorBinding) {
      const response = await this.coordinator.call(bindMethod, [coordinatorParams]);
      coordinatorBinding = {
        sessionToken: response.session_token,
        clientIdentity: response.client_identity,
      };
      await this.identity.recordBinding(this.executionId, "coordinator", coordinatorBinding);
    }

    await Promise.all(
      this.partyConnections.map(async (party) => {
        let binding = await this.identity.getBinding(this.executionId, party.role);
        if (binding) return;
        // Parties register an execution independently, so the coordinator can admit this
        // client while a slower party has not registered it yet. Only that error is retried:
        // a party that rejects this client for any other reason fails the bind immediately.
        const response = await poll(
          `Waiting for ${party.role} to register the execution`,
          async () => {
            try {
              return await party.socket.call(bindMethod, [partyParams(coordinatorBinding)]);
            } catch (error) {
              if (/execution is not registered/i.test(error.message)) return null;
              throw error;
            }
          },
          { timeoutMs: PARTY_REGISTRATION_TIMEOUT_MS },
        );
        binding = {
          sessionToken: response.session_token,
          clientIdentity: response.client_identity,
        };
        await this.identity.recordBinding(this.executionId, party.role, binding);
      }),
    );

    this.wasmClient = StoffelWasmClient.fromPublicKey(
      material.ecdsaPublicKey,
      this.parties,
      this.threshold,
    );
    // Each signed request carries its own fresh random nonce and timestamp
    // (see `_buildSignedRequest`) rather than a shared counter, so unlike
    // before there's nothing to persist or resume here - opening the same
    // execution id from multiple tabs (or after a reload) just yields
    // independent, equally valid handles, with no shared client-side state
    // for them to fall out of sync on.
    this.wasmExecution = this.wasmClient.open_execution(this.executionId);
    // Kept only to serialize `_buildSignedRequest`'s own signing step (not for
    // nonce-uniqueness - random nonces don't need that); a fixed, stable key
    // per identity/execution is all that's needed for that.
    this._signLockKey = `stoffel:webauthn-session:sign-lock:${bytesHex(material.ecdsaPublicKey)}:${this.executionId}`;
  }

  /** The bind requests for a pre-registered execution: one WebAuthn assertion (at most one
   * prompt per session) covering this session's keys, resolved by the coordinator against the
   * execution's registered identities. */
  async _webauthnBindRequests(executionIdBytes) {
    const material = await this.identity.getBindMaterial(this.executionId);
    const assertion = {
      authenticator_data: toBytesArray(material.assertion.authenticatorData),
      client_data_json: toBytesArray(material.assertion.clientDataJson),
      signature: toBytesArray(material.assertion.signature),
    };
    const ecdsaPublicKey = toBytesArray(material.ecdsaPublicKey);
    const ecdhPublicKey = toBytesArray(material.ecdhPublicKey);
    return {
      material,
      bindMethod: "browser_bind_webauthn_identity",
      coordinatorParams: {
        execution_id: executionIdBytes,
        assertion,
        // material.credentialId is undefined for bind material persisted before this field
        // existed (e.g. IndexedDB from an older page load) - send empty, which the
        // coordinator's `!credential_id.is_empty()` check treats as "no index lookup,
        // fall back to the roster scan" rather than an error.
        credential_id: toBytesArray(material.credentialId || new Uint8Array()),
        ecdsa_public_key: ecdsaPublicKey,
        ecdh_public_key: ecdhPublicKey,
      },
      partyParams: (coordinatorBinding) => ({
        execution_id: executionIdBytes,
        client_identity: coordinatorBinding.clientIdentity,
        assertion,
        ecdsa_public_key: ecdsaPublicKey,
        ecdh_public_key: ecdhPublicKey,
      }),
    };
  }

  /** The bind requests for an open execution: no prompt and no registered identity. The
   * session's ECDSA key is the identity and signs the bind; the coordinator binds it to the
   * lowest free slot of `clientSlots`, and each party binds the same session. */
  async _openBindRequests(executionIdBytes) {
    const material = await this.identity.getOpenBindMaterial(this.executionId);
    const signature = toBytesArray(
      await this.identity.signOpenBind(this.executionId, executionIdBytes),
    );
    const params = {
      execution_id: executionIdBytes,
      ecdsa_public_key: toBytesArray(material.ecdsaPublicKey),
      ecdh_public_key: toBytesArray(material.ecdhPublicKey),
      signature,
    };
    return {
      material,
      bindMethod: "browser_bind_open_identity",
      coordinatorParams: { ...params, client_slots: this.clientSlots },
      partyParams: () => params,
    };
  }

  /** Signs and sends one `browser_*` RPC call to the given connection (`this.coordinator`
   * or one of `this.partyConnections`), retrying once with a fresh bind if the server
   * rejects a stale/unknown session token - see the design plan's stale-session fallback. */
  async _signedCall(role, socket, method, bodyValue) {
    const body = textEncoder.encode(JSON.stringify(bodyValue));
    const request = await this._buildSignedRequest(role, socket, method, body);
    try {
      return await socket.call(method, [
        { execution_id: hexToExecutionIdBytes(this.executionId), request },
      ]);
    } catch (error) {
      if (!/session token/i.test(error.message)) throw error;
      await this.identity.forgetBinding(this.executionId, role);
      await this.bind();
      const retryRequest = await this._buildSignedRequest(role, socket, method, body);
      return socket.call(method, [
        { execution_id: hexToExecutionIdBytes(this.executionId), request: retryRequest },
      ]);
    }
  }

  async _buildSignedRequest(role, socket, method, body) {
    const binding = await this.identity.getBinding(this.executionId, role);
    if (!binding) throw new Error(`not bound to ${role} yet - call bind() first`);

    const lockKey = this._signLockKey;
    const sign = async () => {
      // Fresh per request - no shared counter to keep in sync across tabs,
      // reloads, or storage quirks (see `bind()`). `created` bounds how long
      // this request stays valid; `nonce` (16 CSPRNG-random bytes) is what
      // actually prevents replay within that window - the coordinator checks
      // both (see browser_rpc.rs's `NonceBook`).
      const nonce = crypto.getRandomValues(new Uint8Array(16));
      const created = Math.floor(Date.now() / 1000);
      // Build the exact same signature-base bytes the coordinator verifies against by
      // calling into WASM directly (authenticationMessage, exposed specifically for this)
      // rather than reimplementing the byte layout here where it could drift out of sync.
      // `created` crosses the wasm-bindgen boundary as a u64, which maps to BigInt (same
      // convention the old nonce counter used) - the plain-number `created` further below
      // is a separate value, for the outgoing JSON-RPC payload, where BigInt isn't valid.
      // The audience is the server as this page was configured to dial it, so that a node
      // cannot pass this request on to another one.
      const message = authenticationMessage(
        method,
        this.executionId,
        BigInt(created),
        nonce,
        body,
        new URL(socket.url).host,
        binding.sessionToken,
      );
      const ecdsaPublicKey = await this.identity.getEcdsaPublicKey(this.executionId);
      const signature = await this.identity.sign(this.executionId, message);
      return {
        public_key: toBytesArray(ecdsaPublicKey),
        created,
        nonce: Array.from(nonce),
        signature: toBytesArray(signature),
        body: toBytesArray(body),
        session_token: binding.sessionToken,
      };
    };
    return navigator.locks ? navigator.locks.request(lockKey, sign) : sign();
  }

  /** Polls `browser_execution_status` on the coordinator until it reports `round`. */
  async waitForRound(round, { onWaiting, timeoutMs } = {}) {
    return poll(
      `Waiting for ${round}`,
      async () => {
        const status = await this._signedCall(
          "coordinator",
          this.coordinator,
          "browser_execution_status",
          {},
        );
        return status.round === round ? status : null;
      },
      { onWaiting, timeoutMs },
    );
  }

  async executionStatus() {
    return this._signedCall("coordinator", this.coordinator, "browser_execution_status", {});
  }

  /** Reserves the `count` consecutive input indices starting at `inputIndex`, once everybody
   * has joined. The nodes hand out mask shares only after every client has reserved, so call
   * this as soon as the client has joined: `submitInputs` then need not wait until the others
   * have decided on their inputs. It does it itself otherwise. Safe to call again, also after
   * a reload. */
  reserveInputs(inputIndex, count, { onWaiting } = {}) {
    this._reservation ??= (async () => {
      // The coordinator refuses a second reservation, and the first one still holds.
      if ((await this.executionStatus()).own_input_reserved) return;
      // People may take any time to join.
      await this.waitForRound("InputMaskReservation", { onWaiting, timeoutMs: Infinity });
      await this._signedCall(
        "coordinator",
        this.coordinator,
        "browser_reserve_mask_indices",
        Array.from({ length: count }, (_, offset) => inputIndex + offset),
      );
    })().catch((error) => {
      this._reservation = null;
      throw error;
    });
    return this._reservation;
  }

  /** Reserves the `typedInputs.length` consecutive input indices starting at `inputIndex`
   * (one for voting; calculator's Client A owns two), collects a mask-share quorum from the
   * configured parties, masks `typedInputs` (via the WASM client's pure field-arithmetic
   * `mask_inputs` - unaffected by any of the WebAuthn machinery above), and submits them.
   * Mirrors voting/calculator's existing cast-a-vote flow exactly, just generalized behind
   * this one call. */
  async submitInputs(inputIndex, typedInputs, { onWaiting } = {}) {
    const count = typedInputs.length;
    await this.reserveInputs(inputIndex, count, { onWaiting });

    const maskResponses = await this._collectMaskShares(inputIndex, count, { onWaiting });
    const masked = this.wasmExecution.mask_inputs(BigInt(inputIndex), typedInputs, maskResponses);

    const status = await this.waitForRound("InputCollection", { onWaiting });
    // Every node checks this signature, so the coordinator cannot alter the inputs.
    const signature = await this.identity.sign(
      this.executionId,
      this.wasmExecution.masked_inputs_message(
        Uint8Array.from(status.registration_nonce),
        status.client_index,
        BigInt(inputIndex),
        masked,
      ),
    );
    await this._signedCall("coordinator", this.coordinator, "browser_submit_masked_inputs", {
      first_index: inputIndex,
      masked_inputs: toPlain(masked).map((entry) => entry.masked_input),
      signature: toBytesArray(signature),
    });
  }

  async _collectMaskShares(inputIndex, count, { onWaiting, timeoutMs = 180_000 } = {}) {
    const responses = new Map();
    const started = Date.now();
    while (responses.size < this.maskShareQuorum && Date.now() - started < timeoutMs) {
      await Promise.all(
        this.partyConnections.map(async (party, index) => {
          if (responses.has(index)) return;
          try {
            const response = await this._signedCall(
              party.role,
              party.socket,
              "browser_assigned_mask_shares",
              { start: inputIndex, count },
            );
            if (response) responses.set(index, response);
          } catch (_error) {
            // A delayed party is expected to be survivable - robust reconstruction
            // verifies the first quorum of distinct party shares before using it.
          }
        }),
      );
      if (responses.size < this.maskShareQuorum) {
        onWaiting?.(`Collecting mask shares · ${responses.size} / ${this.maskShareQuorum}`);
        await sleep(700);
      }
    }
    if (responses.size < this.maskShareQuorum) {
      throw new Error(`Only ${responses.size} of ${this.maskShareQuorum} required mask shares arrived`);
    }
    return Array.from(responses.values());
  }

  /** Waits for, decrypts, and robustly reconstructs the execution's outputs. `outputTypes`
   * is the same `ClientScalarType[]` shape `StoffelWasmClient.decrypt_outputs` already
   * takes. Decryption happens here in JS (via `WebauthnSession.decryptShare`, since only it
   * can reach the non-extractable ECDH key); reconstruction/type-conversion is delegated
   * back to the WASM client's `reconstruct_outputs`, unaffected by any of this. */
  async getOutputs(outputTypes, { onWaiting } = {}) {
    const infoDomain = textEncoder.encode("StoffelOutputShareEncryption");
    const executionIdBytes = new Uint8Array(hexToExecutionIdBytes(this.executionId));
    const info = new Uint8Array(infoDomain.length + executionIdBytes.length);
    info.set(infoDomain, 0);
    info.set(executionIdBytes, infoDomain.length);

    // The coordinator answers with one signed item per node, in arrival order, once enough
    // nodes have sent their shares. `verify_outputs` drops items the named node did not sign
    // and puts the rest in node order. A node whose item is missing or does not decrypt becomes
    // an empty plaintext, which reconstruct_outputs skips by position. If what arrived so far
    // does not reconstruct, the coordinator keeps every share, so this asks again until later
    // shares make it work.
    const status = await this.executionStatus();
    const registrationNonce = Uint8Array.from(status.registration_nonce);
    let attempts = 0;
    return poll(
      "Waiting for outputs",
      async () => {
        const items = await this._signedCall(
          "coordinator",
          this.coordinator,
          "browser_output_shares",
          {},
        );
        if (!items) return null;
        const encrypted = this.wasmExecution.verify_outputs(
          registrationNonce,
          status.client_index,
          this.nodePublicKeys,
          items,
        );
        const plaintexts = await Promise.all(
          encrypted.map(async ({ encapped_key: encappedKey, ciphertext }) => {
            if (!encappedKey.length) return new Uint8Array();
            try {
              return await this.identity.decryptShare(
                this.executionId,
                {
                  encapped_key: Uint8Array.from(encappedKey),
                  ciphertext: Uint8Array.from(ciphertext),
                },
                info,
              );
            } catch (_error) {
              return new Uint8Array();
            }
          }),
        );
        try {
          return this.wasmExecution.reconstruct_outputs(outputTypes, plaintexts);
        } catch (error) {
          attempts += 1;
          if (attempts === 1) console.warn("Output reconstruction failed, waiting for more shares", error);
          return null;
        }
      },
      { onWaiting },
    );
  }
}

function bytesHex(value) {
  return Array.from(value || [], (byte) => Number(byte).toString(16).padStart(2, "0")).join("");
}

export { WebauthnSession } from "./webauthn-session.js";
