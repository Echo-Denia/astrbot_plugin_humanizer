// 达妮娅语音控制面板逻辑
// 通过 AstrBotPluginView 桥接调用 humanizer 插件注册的 Web API
// 注意：iframe 的 origin 是 null，不能直接 fetch（会被 CORS 拦截），
// 必须通过 window.AstrBotPluginView 的 apiGet/apiPost（内部 postMessage 给父页面）。
(function () {
    // 注意：不要缓存 bridge 引用，因为 bridge SDK 可能异步注入。
    // 每次动态读取 window.AstrBotPluginView，确保拿到最新引用。
    function getBridge() {
        return window.AstrBotPluginView || null;
    }

    const el = {
        statusBadge: document.getElementById("statusBadge"),
        metricLoaded: document.getElementById("metricLoaded"),
        metricVram: document.getElementById("metricVram"),
        metricDevice: document.getElementById("metricDevice"),
        metricIdle: document.getElementById("metricIdle"),
        refList: document.getElementById("refList"),
        testText: document.getElementById("testText"),
        testBtn: document.getElementById("testBtn"),
        testResult: document.getElementById("testResult"),
        refreshBtn: document.getElementById("refreshBtn"),
        uploadBtn: document.getElementById("uploadBtn"),
        uploadInput: document.getElementById("uploadInput"),
        audioArea: document.getElementById("audioArea"),
        testAudio: document.getElementById("testAudio"),
        downloadLink: document.getElementById("downloadLink"),
    };

    let currentRef = "";

    // 归一化 bridge 返回：handler 返回 {"ok":true, ...业务字段}，直接返回整个对象
    function normalize(result, fallback) {
        if (result && typeof result === "object") {
            if (result.status === "error") {
                return { ok: false, error: result.message || fallback };
            }
            // 如果结果里有 ok 字段，直接返回它（我的 handler 返回 {"ok":true, ...}）
            return result;
        }
        return { ok: false, error: fallback };
    }

    async function apiGet(endpoint) {
        try {
            const bridge = getBridge();
            if (!bridge || !bridge.apiGet) {
                return { ok: false, error: "bridge 不可用" };
            }
            const result = await bridge.apiGet(endpoint);
            return normalize(result, "请求失败");
        } catch (e) {
            return { ok: false, error: String(e) };
        }
    }

    async function apiPost(endpoint, body) {
        try {
            const bridge = getBridge();
            if (!bridge || !bridge.apiPost) {
                return { ok: false, error: "bridge 不可用" };
            }
            const result = await bridge.apiPost(endpoint, body);
            return normalize(result, "请求失败");
        } catch (e) {
            return { ok: false, error: String(e) };
        }
    }

    function renderStatus(data) {
        if (!data || data.ok === false) {
            el.statusBadge.textContent = "离线";
            el.statusBadge.className = "badge badge-offline";
            el.metricLoaded.textContent = "-";
            el.metricVram.textContent = "-";
            el.metricDevice.textContent = "-";
            el.metricIdle.textContent = "-";
            return;
        }
        el.statusBadge.textContent = data.loaded ? "模型已加载" : "模型已卸载（冷启动）";
        el.statusBadge.className = "badge " + (data.loaded ? "badge-online" : "badge-online");
        el.metricLoaded.textContent = data.loaded ? "已加载" : "未加载";
        el.metricVram.textContent = data.gpu_memory_mb + " MB";
        el.metricDevice.textContent = data.device || "-";
        el.metricIdle.textContent = data.idle_timeout ? data.idle_timeout + "s" : "-";
    }

    function renderReferences(data) {
        if (!data || data.ok === false || !data.items || !data.items.length) {
            el.refList.innerHTML = '<span class="muted">无参考音频，点「上传」添加</span>';
            return;
        }
        const defaultRef = data.default || "";
        if (!currentRef || !data.items.some(function (it) { return it.name === currentRef; })) {
            currentRef = defaultRef;
        }
        el.refList.innerHTML = "";
        data.items.forEach(function (item) {
            const name = item.name;
            const desc = item.desc || "";
            const isDefault = item.is_default;
            const wrap = document.createElement("div");
            wrap.className = "ref-item" + (name === currentRef ? " active" : "");

            const nameSpan = document.createElement("span");
            nameSpan.className = "ref-name";
            nameSpan.textContent = name.replace(".wav", "") + (isDefault ? " ★" : "");
            wrap.appendChild(nameSpan);

            const descSpan = document.createElement("span");
            descSpan.className = "ref-desc";
            descSpan.textContent = desc || "（无描述）";
            wrap.appendChild(descSpan);

            // 操作按钮行
            const actions = document.createElement("div");
            actions.className = "ref-actions-row";

            const editBtn = document.createElement("button");
            editBtn.className = "mini-btn";
            editBtn.title = "编辑描述";
            editBtn.textContent = "✎";
            editBtn.addEventListener("click", function (e) {
                e.stopPropagation();
                editRefDesc(name, desc);
            });
            actions.appendChild(editBtn);

            const delBtn = document.createElement("button");
            delBtn.className = "mini-btn danger";
            delBtn.title = "删除";
            delBtn.textContent = "🗑";
            delBtn.addEventListener("click", function (e) {
                e.stopPropagation();
                deleteRef(name);
            });
            actions.appendChild(delBtn);

            wrap.appendChild(actions);

            // 点击选中
            wrap.addEventListener("click", function () {
                currentRef = name;
                renderReferences(data);
            });
            el.refList.appendChild(wrap);
        });
    }

    async function editRefDesc(name, currentDesc) {
        const newDesc = prompt("输入该音频的描述（可留空）：", currentDesc || "");
        if (newDesc === null) return; // 取消
        const data = await apiPost("refs/update", { name: name, desc: newDesc });
        if (data && data.ok) {
            refreshReferences();
        } else {
            alert("更新失败：" + (data && data.error ? data.error : "未知错误"));
        }
    }

    async function deleteRef(name) {
        if (!confirm("确认删除参考音频 " + name + " ？")) return;
        const data = await apiPost("refs/delete", { name: name });
        if (data && data.ok) {
            if (currentRef === name) currentRef = "";
            refreshReferences();
        } else {
            alert("删除失败：" + (data && data.error ? data.error : "未知错误"));
        }
    }

    async function doUpload(files) {
        if (!files || !files.length) return;
        for (const file of files) {
            const data = await apiUpload("refs/upload", file);
            if (data && data.ok) {
                // 继续
            } else {
                alert("上传 " + file.name + " 失败：" + (data && data.error ? data.error : "未知错误"));
            }
        }
        refreshReferences();
    }

    // 上传：用 bridge.upload（multipart）
    async function apiUpload(endpoint, file) {
        try {
            const bridge = getBridge();
            if (!bridge || !bridge.upload) {
                return { ok: false, error: "bridge 不支持上传" };
            }
            const result = await bridge.upload(endpoint, file);
            return normalize(result, "上传失败");
        } catch (e) {
            return { ok: false, error: String(e) };
        }
    }

    async function refreshStatus() {
        // 首次调用可能因 bridge 时序/后端首连较慢失败，失败后重试一次
        let data = await apiGet("tts/status");
        if (data && data.ok === false) {
            await new Promise(function (r) { setTimeout(r, 800); });
            data = await apiGet("tts/status");
        }
        renderStatus(data);
    }

    async function refreshReferences() {
        const data = await apiGet("refs");
        renderReferences(data);
    }

    async function doTest() {
        const text = el.testText.value.trim();
        if (!text) return;
        el.testBtn.disabled = true;
        el.testResult.textContent = "合成中（首次需冷启动加载模型，约 20-30 秒）…";
        el.audioArea.style.display = "none";
        const data = await apiPost("tts/audio", {
            text: text,
            spk_audio_prompt: currentRef,
        });
        el.testBtn.disabled = false;
        if (data && data.ok && data.audio_base64) {
            el.testResult.textContent = "合成成功（" + data.size + " bytes）";
            // 播放 + 下载
            const binary = atob(data.audio_base64);
            const bytes = new Uint8Array(binary.length);
            for (let i = 0; i < binary.length; i++) bytes[i] = binary.charCodeAt(i);
            const blob = new Blob([bytes], { type: data.mime || "audio/wav" });
            const url = URL.createObjectURL(blob);
            if (el.testAudio) {
                el.testAudio.src = url;
            }
            if (el.downloadLink) {
                el.downloadLink.href = url;
                el.downloadLink.download = data.filename || "tts.wav";
            }
            el.audioArea.style.display = "block";
        } else {
            el.testResult.textContent = "合成失败：" + (data && data.error ? data.error : "未知错误");
        }
    }

    // ---- 配置读取/保存 ----
    const cfgEls = {
        ttsEnable: document.getElementById("cfgTtsEnable"),
        delayEnable: document.getElementById("cfgDelayEnable"),
        trimEnable: document.getElementById("cfgTrimEnable"),
        readNoReplyEnable: document.getElementById("cfgReadNoReplyEnable"),
        saveBtn: document.getElementById("saveBtn"),
        saveResult: document.getElementById("saveResult"),
    };

    async function refreshConfig() {
        const data = await apiGet("config");
        if (!data || data.ok === false || !data.config) {
            return;
        }
        const c = data.config;
        // tts_decide.enable
        if (cfgEls.ttsEnable) cfgEls.ttsEnable.checked = !!(c.tts_decide && c.tts_decide.enable);
        // delay.enable
        if (cfgEls.delayEnable) cfgEls.delayEnable.checked = !!(c.delay && c.delay.enable);
        // trim.enable
        if (cfgEls.trimEnable) cfgEls.trimEnable.checked = !!(c.trim && c.trim.enable);
        // read_no_reply.enable
        if (cfgEls.readNoReplyEnable) cfgEls.readNoReplyEnable.checked = !!(c.read_no_reply && c.read_no_reply.enable);
    }

    async function saveConfig() {
        if (!cfgEls.saveBtn) return;
        cfgEls.saveBtn.disabled = true;
        cfgEls.saveResult.textContent = "保存中…";
        const body = {
            tts_decide: { enable: cfgEls.ttsEnable ? cfgEls.ttsEnable.checked : false },
            delay: { enable: cfgEls.delayEnable ? cfgEls.delayEnable.checked : false },
            trim: { enable: cfgEls.trimEnable ? cfgEls.trimEnable.checked : false },
            read_no_reply: { enable: cfgEls.readNoReplyEnable ? cfgEls.readNoReplyEnable.checked : false },
        };
        const data = await apiPost("config/save", body);
        cfgEls.saveBtn.disabled = false;
        if (data && data.ok) {
            cfgEls.saveResult.textContent = "已保存 ✓";
        } else {
            cfgEls.saveResult.textContent = "保存失败：" + (data && data.error ? data.error : "未知错误");
        }
    }

    async function init() {
        if (el.refreshBtn) el.refreshBtn.addEventListener("click", function () { refreshStatus(); refreshReferences(); refreshConfig(); });
        if (el.testBtn) el.testBtn.addEventListener("click", doTest);
        if (cfgEls.saveBtn) cfgEls.saveBtn.addEventListener("click", saveConfig);
        // 上传按钮
        if (el.uploadBtn && el.uploadInput) {
            el.uploadBtn.addEventListener("click", function () { el.uploadInput.click(); });
            el.uploadInput.addEventListener("change", function () {
                doUpload(el.uploadInput.files);
                el.uploadInput.value = "";
            });
        }
        // 等 bridge ready 再发起请求，避免 bridge 未初始化导致失败
        const bridge = getBridge();
        if (bridge && typeof bridge.ready === "function") {
            try {
                await bridge.ready();
            } catch (e) {
                // 忽略，直接尝试
            }
        }
        refreshStatus();
        refreshReferences();
        refreshConfig();
    }

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", function () { init(); });
    } else {
        init();
    }
})();
