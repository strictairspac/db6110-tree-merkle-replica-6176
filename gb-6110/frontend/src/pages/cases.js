import { api } from "../api/workbench.js";
import { errorText, field } from "../components/common/fields.js";
import { empty, pageHeading, section } from "../components/common/panel.js";
import { table } from "../components/common/table.js";
import { submit } from "../hooks/submit.js";
import { navigate } from "../router/router.js";
import { el } from "../utils/dom.js";
import { time } from "../utils/format.js";

function expired(item) {
  return Boolean(item?.expires_at && item.expires_at * 1000 <= Date.now());
}

function queueForm(config, selected) {
  const form = el("form", {class: "queue-form"},
    field(config.parameter_label, el("input", {
      name: "parameter", type: "number", min: 1, max: config.max_parameter, required: true, value: config.default_parameter,
    })),
    el("button", {type: "submit"}, "提交执行"), errorText());
  submit(form, async values => {
    const run = await api.enqueue(selected.id, {parameter: Number(values.get("parameter"))});
    navigate(`runs/${run.id}`);
  });
  return form;
}

function digestLine(selected) {
  const digests = selected.snapshot_digests;
  if (!digests) return null;
  const short = digest => digest ? `${digest.slice(0, 12)}…` : "—";
  return el("p", {class: "digest-line"},
    `主侧快照 ${short(digests.reference)} · 副侧快照 ${short(digests.replica)}`);
}

function registration(config, selected) {
  const data = selected ? JSON.stringify(selected.payload, null, 2) : "{}";
  const form = el("form", {id: "case-form"},
    field("名称", el("input", {name: "title", required: true, minlength: 2, maxlength: 120, value: selected ? `${selected.title} · 复演` : ""})),
    field("说明", el("input", {name: "description", maxlength: 420, value: selected?.description || ""})),
    field(`${config.unit}内容`, el("textarea", {name: "payload", spellcheck: "false", required: true, rows: 12}, data),
      selected ? "可以保留演示数据，也可以编辑 JSON 后保存。" : "输入业务 JSON。"),
    field("到期时间（可选）", el("input", {name: "expires_at", type: "datetime-local"}),
      "留空按默认留存期；到期后停止接受新点验。"),
    errorText(), el("button", {type: "submit"}, "保存资料"));
  submit(form, async values => {
    let payload;
    try {
      payload = JSON.parse(values.get("payload"));
    } catch {
      throw new Error("资料 JSON 无法解析，请检查括号、引号和逗号");
    }
    const body = {title: values.get("title"), description: values.get("description"), payload};
    const deadline = values.get("expires_at");
    if (deadline) body.expires_at = new Date(deadline).toISOString();
    const entry = await api.createCase(body);
    navigate(`cases/${entry.id}`);
  });
  return form;
}

export async function casesPage(config, user, route) {
  const cases = await api.cases();
  const selected = cases.find(item => item.id === route.id) ?? cases.at(-1);
  const operator = user.role === "operator";
  return el("div", {class: "page"},
    pageHeading(config.modules[1], `${config.unit} · ${config.fixture}`),
    section("资料目录", cases.length ? table(["编号", "名称", "说明", "到期", "操作"], cases.map(item =>
      [item.code, item.title, item.description, item.expires_at ? time(item.expires_at) : "长期",
        el("a", {href: `#cases/${item.id}`, "aria-current": item.id === selected?.id ? "true" : null}, "选用")]), "资料目录") :
      empty("这里还没有资料。")),
    el("div", {class: "split case-split"},
      section(selected ? selected.title : "等待选择资料", selected ?
        [el("p", {}, selected.description),
          el("p", {}, expired(selected) ? `已于 ${time(selected.expires_at)} 到期` :
            `留存至 ${selected.expires_at ? time(selected.expires_at) : "长期"}`),
          digestLine(selected),
          operator ? (expired(selected) ?
            empty("资料已到期，停止接受新点验；已排队的批次会照常跑完。") : queueForm(config, selected)) :
            empty("当前账号可查看此资料。"),
          el("details", {}, el("summary", {}, "查看业务数据"), el("pre", {}, JSON.stringify(selected.payload, null, 2)))] :
        empty("先登记一条资料，再提交执行。")),
      operator ? section("登记新资料", registration(config, selected)) : null));
}
