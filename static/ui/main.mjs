// 前端入口（ES module，defer 加载，DOM 就绪后执行）。
// app.js 仍是经典脚本（内部有 IIFE / 顶层 await，且被 scripts/ 测试按文本抽取），
// 这里按序加载它，模块拆分在 app.js 内部逐步推进。
await import("../app.js");
