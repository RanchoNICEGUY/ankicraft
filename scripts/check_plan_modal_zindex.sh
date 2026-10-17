#!/usr/bin/env bash
# ==============================================================================
# F-01 渲染层级验证：拆卡方案弹窗的确认按钮是否真的没被加载遮罩盖住。
#
# 为什么单靠 jsdom 不够：
#   jsdom 没有布局引擎，getBoundingClientRect() 全返回 0，也不实现
#   elementFromPoint() —— 能验「状态」（遮罩 display 是否为 none），
#   验不了「渲染结果」（按钮是否真的能被点到）。
#   所以这一层交给真实 Chrome，用 elementFromPoint 命中测试。
#
# 做法：
#   临时生成一个最小复现页，用**线上同一份** style.css 叠放
#   #loading(.gen-fullscreen-overlay) 与 #plan-modal(.modal-overlay)，
#   取确认按钮中心点的最上层元素，断言它不是遮罩。
#
# 退出码：0 通过 / 1 失败
# ==============================================================================
set -uo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
STATIC="$ROOT/static"
PORT="${PORT:-8766}"
CHROME="/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"

if [ ! -x "$CHROME" ]; then
  echo "跳过：未找到 Chrome（$CHROME）"
  exit 0
fi

# --- 生成最小复现页 -----------------------------------------------------------
# 两种状态都要验：
#   A. 修复后 —— 弹窗出现时遮罩已隐藏（display:none）
#   B. 反例   —— 遮罩可见时，确认按钮必须确实被盖住（证明这条断言有意义）
cat > "$STATIC/_check_f01.html" <<'EOF'
<!doctype html><html><head><meta charset="utf-8">
<link rel="stylesheet" href="/style.css"></head><body>
<div id="loading" class="loading-state gen-fullscreen-overlay" style="display:none">
  <div style="background:#fff;width:320px;height:220px">LOADING</div>
</div>
<div class="modal-overlay" id="plan-modal" style="display:flex">
  <div class="modal-box plan-modal-box">
    <button id="plan-confirm" class="primary-btn">确认，开始生成</button>
  </div>
</div>
<pre id="out">PENDING</pre>
<script>
function probe(){
  var btn=document.getElementById('plan-confirm');
  var r=btn.getBoundingClientRect();
  var top=document.elementFromPoint(r.left+r.width/2, r.top+r.height/2);
  return (top && (top===btn || (top.closest && top.closest('#plan-confirm')))) ? 'BUTTON' : 'BLOCKED:'+(top?(top.id||top.className):'null');
}
setTimeout(function(){
  var loading=document.getElementById('loading');
  var zl=getComputedStyle(loading).zIndex, zp=getComputedStyle(document.getElementById('plan-modal')).zIndex;
  // 状态 A：遮罩隐藏（修复后的真实状态）
  var a=probe();
  // 状态 B：把遮罩显示出来，验证它确实会挡住按钮
  loading.style.display='flex';
  var b=probe();
  document.getElementById('out').textContent='RESULT zLoading='+zl+' zPlan='+zp+' fixed='+a+' masked='+b;
},400);
</script></body></html>
EOF

# --- 起本地静态服务 -----------------------------------------------------------
cd "$STATIC"
python3 -m http.server "$PORT" --bind 127.0.0.1 >/dev/null 2>&1 &
SP=$!
sleep 1

LINE="$("$CHROME" --headless=new --disable-gpu --no-sandbox \
  --user-data-dir=/tmp/f01-chrome --window-size=1200,800 \
  --virtual-time-budget=4000 --dump-dom \
  "http://127.0.0.1:$PORT/_check_f01.html" 2>/dev/null | grep -oE 'RESULT[^<]*' | head -1)"

kill $SP 2>/dev/null
rm -f "$STATIC/_check_f01.html"
rm -rf /tmp/f01-chrome

echo "== F-01 渲染层级验证 =="
echo "  $LINE"

if [ -z "$LINE" ]; then
  echo "  FAIL  未取到探针结果（Chrome 执行异常）"
  exit 1
fi

# 修复状态必须可点
case "$LINE" in *"fixed=BUTTON"*) echo "  PASS  遮罩隐藏时确认按钮可点击";;
  *) echo "  FAIL  遮罩隐藏时确认按钮仍不可点击（层级或结构有问题）"; exit 1;; esac

# 反例必须被挡（证明这条断言不是恒真）
case "$LINE" in *"masked=BLOCKED:"*) echo "  PASS  遮罩可见时确认按钮确实被挡住（反例成立）";;
  *) echo "  FAIL  反例不成立：遮罩可见却没挡住按钮，说明该断言无意义"; exit 1;; esac

echo "  结论：F-01 修复在两个层面均成立"
exit 0
