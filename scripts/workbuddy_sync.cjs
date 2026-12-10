"use strict";
// Reuse WorkBuddy's installed SDK in this separate process.
const fs = require("node:fs");
const Module = require("node:module");
const path = require("node:path");
const { randomUUID, randomBytes, createHash } = require("node:crypto");
const http = require("node:http");
let sending = false;
let creationSubmitted = false;
const CREATE_TAG = "ai_collaboration_create";

function admissionId() {
  const bytes = randomBytes(16);
  bytes.writeUIntBE(Date.now(), 0, 6);
  bytes[6] = (bytes[6] & 15) | 112;
  bytes[8] = (bytes[8] & 63) | 128;
  return bytes.toString("hex");
}

function promptReady(state) {
  // These native terminal states all accept PROMPT_SENT to start working.
  return ["idle", "error", "failed", "terminated"].includes(state);
}

function workspacePath(value) {
  if (typeof value !== "string" || !path.isAbsolute(value)) return null;
  const location = path.resolve(value);
  return process.platform === "win32" ? location.toLowerCase() : location;
}

function inWorkspace(info, workspace) {
  return info?.space?.spaceId === workspace.id &&
    workspacePath(info.space.cwd) === workspacePath(workspace.createFolderPath);
}

function nativeWireText(text) {
  try {
    const payload = JSON.parse(text);
    const fields = ["message", "source", "source_conversation"];
    if (payload && !Array.isArray(payload) && Object.keys(payload).length === fields.length &&
        fields.every(key => typeof payload[key] === "string")) {
      // The remote layer expands raw @skill: mentions. Preserve JSON values,
      // but keep those mentions inert until the receiving AI decodes the body.
      return text.replace(/@/g, "\\u0040");
    }
  } catch (_) {}
  return text;
}

async function consumePermission(input) {
  if (!input.permit || typeof input.permit.ticket !== "string" ||
      !Number.isInteger(input.consumePort) || input.consumePort < 1 || input.consumePort > 65535) {
    throw new Error("原生投递缺少一次性后台许可");
  }
  const binding = {ticket: input.permit.ticket, task_id: input.permit.task_id,
    action: input.permit.action || "task", target: input.target, message_id: input.messageId,
    text_hash: createHash("sha256").update(input.text, "utf8").digest("hex")};
  // Absence continues to mean ordinary delivery for existing callers.
  if (input.mode === "create_chat") binding.operation = "create_chat";
  const body = JSON.stringify(binding);
  const permission = await new Promise((resolve, reject) => {
    const req = http.request({hostname: "127.0.0.1", port: input.consumePort,
      path: "/collaboration/consume", method: "POST",
      headers: {"Content-Type": "application/json", "Content-Length": Buffer.byteLength(body)}}, res => {
      let data = "";
      res.on("data", chunk => {
        data += chunk;
        if (Buffer.byteLength(data) > 65536) req.destroy(new Error("投递许可响应过长"));
      });
      res.on("error", reject);
      res.on("aborted", () => reject(new Error("后台许可回执中断，未投递")));
      res.on("end", () => {
        try {
          if (res.statusCode !== 200) throw new Error("后台拒绝最终投递许可");
          resolve(JSON.parse(data));
        } catch (error) { reject(error); }
      });
    });
    req.setTimeout(20000, () => req.destroy(new Error("后台许可核验超时，未投递")));
    req.on("error", reject);
    req.end(body);
  });
  if (permission.allowed !== true || typeof permission.allow_busy !== "boolean") {
    throw new Error("后台未确认最终投递许可");
  }
  if (input.mode === "create_chat" && (permission.operation !== "create_chat" ||
      typeof permission.create_marker !== "string" || !/^[0-9a-f]{32}$/.test(permission.create_marker))) {
    throw new Error("后台未确认创建操作与持久归属标记");
  }
  return permission;
}

async function main() {
  const input = JSON.parse(fs.readFileSync(0, "utf8"));
  const creating = input.mode === "create_chat";
  if (creating) {
    if (input.managed !== true || input.confirmDelivery !== true ||
        input.permit?.operation !== "create_chat" ||
        !/^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$/.test(input.conversationId || "") ||
        input.target?.software !== "workbuddy" || input.target?.conversation_id !== input.conversationId ||
        typeof input.target?.device_id !== "string" || !input.target.device_id ||
        !Number.isInteger(input.waitIdle) || input.waitIdle < 0 || input.waitIdle > 600 ||
        typeof input.messageId !== "string" || !/^[A-Za-z0-9._:-]{1,200}$/.test(input.messageId)) {
      throw new Error("新建原聊天需要明确的本机目标和创建专用许可");
    }
    let payload;
    try { payload = JSON.parse(input.text); } catch (_) {}
    const fields = ["message", "source", "source_conversation"];
    if (!payload || Array.isArray(payload) || Object.keys(payload).length !== fields.length ||
        !fields.every(key => typeof payload[key] === "string" && payload[key].trim()) ||
        Buffer.byteLength(payload.message, "utf8") > 65536) {
      throw new Error("新建原聊天的首条业务消息须保留三个标准字段");
    }
  } else if (input.permit?.operation === "create_chat") {
    throw new Error("创建专用许可不能用于普通原生操作");
  }
  const bundle = new Module(input.sdkFile, module);
  bundle.filename = input.sdkFile;
  bundle.paths = Module._nodeModulePaths(path.dirname(input.sdkFile));
  bundle._compile(
    fs.readFileSync(input.sdkFile, "utf8") +
      "\ninit_lib(); module.exports.channelSdk = lib_exports;",
    input.sdkFile,
  );
  const { sdk } = await bundle.exports.channelSdk.handshake({
    userId: input.userId,
    deviceId: input.clientId,
    clientType: "desktop",
    fetchCredentials: async () => input.credentials,
    onMetric: () => {},
    onTrace: () => {},
    logger: { error: () => {}, info: () => {}, debug: () => {} },
    logLevel: "error",
  });
  if (!sdk || typeof sdk.close !== "function") {
    throw new Error("WorkBuddy 原生 SDK 缺少可用的关闭接口，未执行操作");
  }
  try {
    const channel = "executor:" + input.deviceId;
    async function request(type, args, timeoutMs = 40000) {
      const reply = await sdk.request(
        channel,
        { type, args, commandId: randomUUID() },
        { timeoutMs },
      );
      const body = reply.payload;
      if (!body || body.success !== true || body.result?.errorCode) {
        const code = body?.result?.errorCode || body?.code || body?.error?.code;
        const error = new Error(body?.result?.message || body?.error?.message ||
          (typeof body?.error === "string" ? body.error : "宿主拒绝请求"));
        // Only explicit native no-admission codes prove no prompt was accepted.
        // Generic rejections and transport failures after submit stay uncertain.
        error.notSent = ["writer_occupied", "busy", "conversation_busy", "conversation_writer_occupied"]
          .includes(typeof code === "string" ? code.toLowerCase() : "");
        throw error;
      }
      return body.result;
    }
    async function localSpaces() {
      const result = await request("wb:spaces:list", [{}]);
      if (!Array.isArray(result?.items) || result.partial === true || result.hasMore === true || result.nextCursor) {
        throw new Error("WorkBuddy 未能读取本机完整分区目录");
      }
      return result.items.filter(space => space?.transport === "local" &&
        typeof space.id === "string" && space.id && space.id !== "-1");
    }
    function selectSpace(spaces, wanted) {
      const folder = workspacePath(wanted);
      const matches = spaces.filter(space => space.id === wanted || space.name === wanted ||
        (folder !== null && workspacePath(space.createFolderPath) === folder));
      if (matches.length !== 1 || workspacePath(matches[0].createFolderPath) === null) {
        throw new Error("WorkBuddy 未确认唯一可用的本机分区");
      }
      return matches[0];
    }
    if (input.mode === "find_chats") {
      if (typeof input.query !== "string" || input.query.length > 200) {
        throw new Error("聊天标题查询无效");
      }
      // The installed remote binding delegates list to the native local catalog.
      // Page through info metadata only. requests/inputHistory contain bodies and
      // must never be used as a substitute for this directory.
      const chats = [];
      const seen = new Set();
      const size = 100;
      const workspace = input.workspace === undefined ? undefined : selectSpace(await localSpaces(), input.workspace);
      for (let page = 1; ; page++) {
        const filters = workspace ? {workspacePath: workspace.createFolderPath} : {};
        const result = await request("wb:conversations:list", [{page, size, ...filters}]);
        if (!result || !Array.isArray(result.items)) throw new Error("聊天目录格式不受支持");
        if (workspace && result.partial === true) return {chats, complete: false};
        let added = 0;
        for (const info of result.items) {
          if (!info || (info.transport !== undefined && info.transport !== "local")) continue;
          if (typeof info.id !== "string" || !info.id) throw new Error("聊天目录缺少编号");
          if (seen.has(info.id)) continue;
          seen.add(info.id);
          added++;
          const title = typeof info.title === "string" ? info.title : "";
          if (title.toLocaleLowerCase().includes(input.query.toLocaleLowerCase())) {
            if (workspace) {
              const snapshot = await request("wb:conversations:get", [info.id]);
              const verified = snapshot?.info;
              if (verified?.id !== info.id || verified.transport !== "local" || !inWorkspace(verified, workspace)) continue;
              return {chats: [{id: info.id, title}], complete: true};
            }
            chats.push({id: info.id, title});
          }
        }
        if (result.partial === true) return {chats, complete: false};
        const total = Number.isInteger(result.total) && result.total >= 0 ? result.total : undefined;
        const more = typeof result.hasMore === "boolean" ? result.hasMore :
          total !== undefined ? page * size < total : result.items.length >= size;
        if (!more) return {chats, complete: true};
        if (!added || !result.items.length) return {chats, complete: false};
      }
    }
    if (!["status", "send", "create_chat"].includes(input.mode)) throw new Error("不支持该原生操作");
    const observeStatus = input.mode === "status" && input.observeStatus === true;
    const checkProgress = observeStatus && typeof input.messageId === "string" &&
      /^[0-9a-f]{32}$/.test(input.messageId);
    const until = Date.now() + input.waitIdle * 1000;
    let snapshot;
    let createMarker;
    let workspace;
    const checkCreated = value => {
      if (value?.info?.id !== input.conversationId || value.info.transport !== "local" ||
          value.info.tags?.[CREATE_TAG] !== createMarker) {
        throw new Error("新建原聊天的编号、软件路由或归属标记未获确认");
      }
    };
    if (creating) {
      const permission = await consumePermission(input);
      // Only the opaque ticket's persisted backend binding supplies this marker.
      // Peer tags and unapproved permit/input extras never supply authority.
      createMarker = permission.create_marker;
      const {workspace: requestedWorkspace, model} = permission.create_options ?? {};
      let newWorkspaceName;
      let existingSpaces;
      if (requestedWorkspace !== undefined) {
        if (typeof requestedWorkspace !== "string" || !requestedWorkspace) {
          throw new Error("后台未确认分区名称");
        }
        existingSpaces = await localSpaces();
        if (requestedWorkspace.startsWith("new:")) {
          newWorkspaceName = requestedWorkspace.slice(4);
          if (!newWorkspaceName || newWorkspaceName !== newWorkspaceName.trim() ||
              newWorkspaceName.startsWith("-")) {
            throw new Error("WorkBuddy 新建分区需要完整名称");
          }
          if (existingSpaces.some(space => typeof space.name === "string" &&
              space.name.toLowerCase() === newWorkspaceName.toLowerCase())) {
            throw new Error("WorkBuddy 已有同名分区，未新建");
          }
        } else {
          workspace = selectSpace(existingSpaces, requestedWorkspace);
        }
      }
      if (model !== undefined) {
        if (typeof model !== "string" || !model.trim()) throw new Error("后台未确认模型编号");
        const catalog = await request("wb:models:list", [{ scope: "conversation" }]);
        if (!Array.isArray(catalog?.items) || !catalog.items.some(entry =>
          (entry?.id === model || entry?.modelId === model) && entry.disabled !== true && entry.available !== false)) {
          throw new Error("WorkBuddy 未确认该模型可用，未新建");
        }
      }
      creationSubmitted = true;
      if (newWorkspaceName !== undefined) {
        workspace = await request("wb:spaces:create", [{name: newWorkspaceName}]);
        if (workspace?.transport !== "local" || workspace.name !== newWorkspaceName ||
            typeof workspace.id !== "string" || !workspace.id || workspace.id === "-1" ||
            existingSpaces.some(space => space.id === workspace.id) ||
            workspacePath(workspace.createFolderPath) === null) {
          throw new Error("WorkBuddy 未确认新建分区，首信未提交");
        }
      }
      snapshot = await request("wb:conversations:create", [{
        conversationId: input.conversationId, transport: "local", origin: "desktop", kind: "task",
        tags: {[CREATE_TAG]: createMarker},
        ...(workspace ? {spaceId: workspace.id} : {}),
      }]);
      // An empty/ambiguous create reply does not become a first-send attempt.
      // Recovery, if implemented later, must be a separate metadata-only step.
      checkCreated(snapshot);
      if (model !== undefined) {
        await request("wb:conversations:configSetModel", [input.conversationId, model]);
      }
      if (model !== undefined || workspace) {
        snapshot = await request("wb:conversations:get", [input.conversationId]);
        checkCreated(snapshot);
        // The local setter acknowledges persistence. A new chat's get result can omit the model.
        const configuredModel = snapshot.info.desiredConfig?.model;
        if (model !== undefined && configuredModel !== undefined && configuredModel !== model) {
          throw new Error("WorkBuddy 未确认新聊天的指定模型");
        }
      }
    }
    const finish = result => creating ? {...result, created_chat: {
      device_id: input.target.device_id, software: "workbuddy", conversation_id: input.conversationId,
    }} : result;
    do {
      if (!snapshot) {
        snapshot = await request("wb:conversations:get", [input.conversationId], observeStatus ? 1800 : 40000);
      }
      if (snapshot?.info?.id !== input.conversationId) {
        throw new Error("返回的聊天编号不匹配，未发信");
      }
      if (creating) checkCreated(snapshot);
      if (workspace && !inWorkspace(snapshot.info, workspace)) {
        throw new Error("WorkBuddy 未确认新聊天位于指定分区");
      }
      if (input.managed && input.mode !== "status" && !promptReady(snapshot.info.state) && !input.waitIdle) {
        throw new Error("WorkBuddy 原聊天忙，未提交；不支持忙时插入");
      }
      if (input.mode === "status" || !input.waitIdle || promptReady(snapshot.info.state)) {
        break;
      }
      if (Date.now() >= until) throw new Error("等待对方空闲超时，未发信");
      await new Promise((resolve) => setTimeout(resolve, 3000));
      snapshot = undefined;
    } while (true);
    if (input.mode === "status") {
      const result = { state: snapshot.info.state, title: snapshot.info.title };
      if (observeStatus && ["working", "planning"].includes(snapshot.info.state)) result.chat_state = "running";
      if (observeStatus && snapshot.info.state === "idle") result.chat_state = "idle";
      if (checkProgress) {
        try {
          const history = await request("wb:conversations:requests", [input.conversationId, 0, 24], 2000);
          const matches = Array.isArray(history?.items) ? history.items.filter(entry => entry?.id === input.messageId) : [];
          const entry = matches.length === 1 ? matches[0] : null;
          const content = entry?.assistantMessage?.content;
          if (entry?.state === "completed") {
            result.progress = "completed";
          } else if (result.chat_state === "running" && entry?.state === "streaming" && Array.isArray(content) && content.some(block =>
            (block?.type === "text" && typeof block.text === "string" && block.text.trim()) ||
            (block?.type === "tool" && typeof block.toolCallId === "string" && block.toolCallId)
          )) {
            result.progress = "processing";
          }
        } catch (_) {
          // An unavailable live observation does not change the delivery receipt.
        }
      }
      return result;
    }
    if (input.managed && !creating) await consumePermission(input);
    // A timeout after this point is ambiguous. Never automatically publish again.
    sending = true;
    const admission = admissionId();
    const wireText = input.confirmDelivery ? nativeWireText(input.text) : input.text;
    const receipt = await request("wb:conversations:sendPrompt", [
      input.conversationId,
      [{ type: "text", text: wireText }],
      // The installed native admission path enqueues a race with another writer.
      // queueDelivery:'steer' is intentionally absent. No submitted RPC is retried.
      { clientRequestId: input.messageId, _expectQueueReceipt: true,
        ...(input.confirmDelivery ? { _meta: { "codebuddy.ai/conversationRequestId": admission } } : {}) },
    ]);
    if (!input.confirmDelivery) {
      return finish({ state: "accepted", route: receipt?.disposition === "queued" ? "native-queue" : "native-sendPrompt" });
    }
    if (receipt?.disposition === "queued" && typeof receipt.item?.id === "string" &&
        receipt.item.id && receipt.item.clientRequestId === input.messageId) {
      return finish({state: "accepted", route: "native-queue",
        receipt: {state: "queued", stage: "host_queue", native_id: receipt.item.id, native_request_id: admission}});
    }
    for (let attempt = 0; attempt < 3; attempt++) {
      if (attempt) await new Promise(resolve => setTimeout(resolve, 250));
      try {
        // edge-sync exposes requests, not the desktop-only inputHistory API.
        const history = await request("wb:conversations:requests", [input.conversationId, 0, 3], 3000);
        const matching = Array.isArray(history?.items) ? history.items.filter(entry => entry?.id === admission) : [];
        const entry = matching.length === 1 ? matching[0] : null;
        const content = entry?.userMessage?.content;
        const accepted = Array.isArray(content) && content.length === 1 &&
          content[0]?.type === "text" && content[0].text === wireText;
        if (accepted) return finish({state: "accepted", route: "native-sendPrompt",
          receipt: {state: "accepted", stage: "native_host", native_id: admission}});
      } catch (_) {
        // Only bounded reads may repeat. No failure can resubmit the prompt.
      }
    }
    return finish({state: "uncertain", route: "native-sendPrompt"});
  } finally {
    // Await native transport shutdown before process.exit closes libuv handles.
    await sdk.close();
  }
}

main().then(
  (result) => {
    console.log(JSON.stringify({ event: "result", result }));
    process.exit(0);
  },
  (error) => {
    console.log(JSON.stringify({
      event: "error",
      state: creationSubmitted || sending && error.notSent !== true ? "uncertain" : "not_sent",
      error: String(error.message).slice(0, 240),
    }));
    process.exit(1);
  },
);
