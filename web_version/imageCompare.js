import { app } from "/scripts/app.js";
import { ComfyWidgets } from "/scripts/widgets.js";

const NODES = new Set([
	"ImageCompare_clh",
	"ImageCompareRef_clh",
	"ImageSkip_clh",
	"AudioCompare_clh",
	"AudioCompareRef_clh",
	"AudioSkip_clh",
	"VideoCompare_clh",
	"VideoCompareRef_clh",
	"VideoSkip_clh",
]);

// 用一个只读控件显示结果：经典模式和 Nodes 2.0 都按 widgets 渲染，两边都能看到
app.registerExtension({
	name: "clh.ImageCompare",
	async beforeRegisterNodeDef(nodeType, nodeData) {
		if (!NODES.has(nodeData.name)) {
			return;
		}

		const help = nodeData.description ?? "";
		const onNodeCreated = nodeType.prototype.onNodeCreated;
		nodeType.prototype.onNodeCreated = function () {
			onNodeCreated?.apply(this, arguments);
			const widget = ComfyWidgets["STRING"]?.(this, "result", ["STRING", { multiline: false }], app)?.widget;
			if (!widget) {
				return;
			}
			widget.value = "尚未运行";
			this.clhResult = widget;
		};

		// 重新打开工作流时清掉上次的结论，免得没跑就显示一致
		const onConfigure = nodeType.prototype.onConfigure;
		nodeType.prototype.onConfigure = function () {
			onConfigure?.apply(this, arguments);
			if (this.clhResult) {
				this.clhResult.value = "尚未运行";
			}
		};

		const onExecuted = nodeType.prototype.onExecuted;
		nodeType.prototype.onExecuted = function (message) {
			onExecuted?.apply(this, arguments);
			const text = message?.text?.[0];
			if (text == null || !this.clhResult) {
				return;
			}
			this.clhResult.value = text;
			// 节点刚建好时 DOM 还没挂载，element 可能为 undefined
			const el = this.clhResult.element;
			if (el) {
				el.readOnly = true;
				el.value = text;
				el.style.color = message.ok?.[0] === true ? "#2f9e44" : "#e03131";
			}
			app.graph.setDirtyCanvas(true, false);
		};

		// Nodes 2.0 下节点是 DOM，右上角插一个问号；经典模式没有节点 DOM，插不进去就不显示
		const onAdded = nodeType.prototype.onAdded;
		nodeType.prototype.onAdded = function () {
			onAdded?.apply(this, arguments);
			attachHelp(this, help);
		};

		const onDrawForeground = nodeType.prototype.onDrawForeground;
		nodeType.prototype.onDrawForeground = function () {
			onDrawForeground?.apply(this, arguments);
			// Vue 重渲染会把按钮换掉，这里顺手补回来
			if (!this.clhHelp?.isConnected) {
				attachHelp(this, help);
			}
		};
	},
});

function attachHelp(node, text) {
	const root = document.querySelector(`[data-node-id="${node.id}"]`);
	if (!root || root.querySelector(".clh-help")) {
		return;
	}
	if (getComputedStyle(root).position === "static") {
		root.style.position = "relative";
	}
	const button = document.createElement("button");
	button.className = "clh-help";
	button.textContent = "?";
	button.title = "使用说明";
	button.style.cssText =
		"position:absolute;top:5px;right:8px;z-index:10;width:16px;height:16px;padding:0;" +
		"border-radius:50%;border:1px solid #6b6b74;background:#2b2b31;color:#c8c8d0;" +
		"font:11px/14px system-ui,sans-serif;cursor:pointer;";
	button.addEventListener("pointerdown", (event) => event.stopPropagation());
	button.addEventListener("click", (event) => {
		event.stopPropagation();
		showHelp(text);
	});
	root.appendChild(button);
	node.clhHelp = button;
}

function showHelp(text) {
	const mask = document.createElement("div");
	mask.style.cssText =
		"position:fixed;inset:0;z-index:99999;background:rgba(0,0,0,.55);" +
		"display:flex;align-items:center;justify-content:center;padding:24px;";
	const panel = document.createElement("div");
	panel.style.cssText =
		"max-width:620px;max-height:72vh;overflow:auto;background:#1e1e22;color:#dcdcdc;" +
		"padding:20px 24px;border-radius:10px;font:13px/1.75 system-ui,sans-serif;" +
		"white-space:pre-wrap;box-shadow:0 12px 40px rgba(0,0,0,.5);";
	panel.textContent = text;
	mask.appendChild(panel);
	mask.addEventListener("click", () => mask.remove());
	document.body.appendChild(mask);
}
