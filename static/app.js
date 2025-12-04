const fileInput = document.getElementById("fileInput");
const fileStatus = document.getElementById("fileStatus");
const video = document.getElementById("previewVideo");
const videoStatus = document.getElementById("videoStatus");

const startSlider = document.getElementById("startSlider");
const endSlider = document.getElementById("endSlider");
const startLabel = document.getElementById("startLabel");
const endLabel = document.getElementById("endLabel");
const rangeStatus = document.getElementById("rangeStatus");

const timeSlider = document.getElementById("timeSlider");
const timeLabel = document.getElementById("timeLabel");
const coverStatus = document.getElementById("coverStatus");

const targetLengthInput = document.getElementById("targetLength");
const autoSpeed = document.getElementById("autoSpeed");
const speedInput = document.getElementById("speedInput");
const speedLabel = document.getElementById("speedLabel");
const speedStatus = document.getElementById("speedStatus");

const convertBtn = document.getElementById("convertBtn");
const convertStatus = document.getElementById("convertStatus");

let sessionId = null;
let currentFileName = null;
let previewReady = false;
let videoDuration = 0;

function resetUI() {
  sessionId = null;
  previewReady = false;
  video.removeAttribute("src");
  video.load();
  videoStatus.textContent = "";
  convertStatus.textContent = "";
  fileStatus.textContent = "";
  startSlider.min = endSlider.min = 0;
  startSlider.max = endSlider.max = 0;
  startSlider.value = endSlider.value = 0;
  startLabel.textContent = "0.00 s";
  endLabel.textContent = "0.00 s";
  rangeStatus.textContent = "";
  timeSlider.min = 0;
  timeSlider.max = 0;
  timeSlider.value = 0;
  timeLabel.textContent = "0.00 s";
  coverStatus.textContent = "";
  speedInput.value = 1;
  speedLabel.textContent = "1.0x";
  speedStatus.textContent = "";
  convertBtn.disabled = true;
}

function updateSpeedUI(len) {
  if (len <= 0) {
    speedStatus.textContent = "片段长度为 0，请调整范围。";
    return;
  }
  let speed = parseFloat(speedInput.value || "1");
  if (!isFinite(speed) || speed <= 0) speed = 1;

  if (autoSpeed.checked) {
    const target = parseFloat(targetLengthInput.value || "5");
    if (isFinite(target) && target > 0) {
      speed = len / target;
      if (speed < 0.25) speed = 0.25;
      if (speed > 8) speed = 8;
      speedInput.value = speed.toFixed(2);
    }
  }

  speedLabel.textContent = speed.toFixed(2) + "x";
  const finalLen = len / speed;
  speedStatus.textContent =
    `原始片段长度约 ${len.toFixed(2)} s，经 ${speed.toFixed(2)}x 倍速后约为 ${finalLen.toFixed(2)} s。`;
}

function updateRangeUI() {
  let start = parseFloat(startSlider.value || "0");
  let end = parseFloat(endSlider.value || "0");

  if (!isFinite(start)) start = 0;
  if (!isFinite(end)) end = 0;

  if (start < 0) start = 0;
  if (end < 0) end = 0;
  if (start > videoDuration) start = videoDuration;
  if (end > videoDuration) end = videoDuration;

  // 保证 start <= end
  if (start > end) {
    // 默认把 start 推回 end
    start = end;
    startSlider.value = start.toFixed(2);
  }

  startLabel.textContent = start.toFixed(2) + " s";
  endLabel.textContent = end.toFixed(2) + " s";

  const len = Math.max(0, end - start);
  rangeStatus.textContent =
    `当前选中范围：${start.toFixed(2)} s ~ ${end.toFixed(2)} s（长度 ${len.toFixed(2)} s）`;

  // 封面 slider 限制在这个范围内
  timeSlider.min = start.toFixed(2);
  timeSlider.max = end.toFixed(2);

  let cover = parseFloat(timeSlider.value || "0");
  if (!isFinite(cover) || cover < start || cover > end) {
    cover = start + len / 2;
    timeSlider.value = cover.toFixed(2);
  }
  timeLabel.textContent = cover.toFixed(2) + " s";
  coverStatus.textContent = `封面将在 ${cover.toFixed(2)} s 处抓取。`;

  updateSpeedUI(len);
}

fileInput.addEventListener("change", async () => {
  const file = fileInput.files[0];
  resetUI();

  if (!file) {
    fileStatus.textContent = "未选择文件";
    return;
  }

  currentFileName = file.name;
  fileStatus.textContent =
    `已选择: ${file.name} (${(file.size / 1024 / 1024).toFixed(2)} MB)，正在上传/转码…`;

  const formData = new FormData();
  formData.append("file", file);

  try {
    const resp = await fetch("/prepare", {
      method: "POST",
      body: formData,
    });

    if (!resp.ok) {
      const detail = await resp.json().catch(() => ({}));
      fileStatus.textContent =
        "上传/转码失败：" + (detail.detail || resp.statusText);
      return;
    }

    const data = await resp.json();
    sessionId = data.session_id;
    const previewUrl = data.preview_url;
    const duration = data.duration;
    videoDuration = duration;

    fileStatus.textContent = `已选择: ${file.name}，后端已转成 mp4。`;
    video.src = previewUrl;
    video.load();

    video.addEventListener(
      "loadedmetadata",
      () => {
        const d = video.duration && isFinite(video.duration)
          ? video.duration
          : duration;

        videoDuration = d;
        videoStatus.textContent = `视频总时长约 ${d.toFixed(2)} s。`;

        startSlider.min = endSlider.min = 0;
        startSlider.max = endSlider.max = d.toFixed(2);

        const recommended = 5;
        let start = 0;
        let end = Math.min(recommended, d);
        if (d > recommended) {
          start = (d - recommended) / 2;
          end = start + recommended;
        }
        startSlider.value = start.toFixed(2);
        endSlider.value = end.toFixed(2);

        timeSlider.value = ((start + end) / 2).toFixed(2);
        timeSlider.min = start.toFixed(2);
        timeSlider.max = end.toFixed(2);
        timeLabel.textContent = timeSlider.value + " s";

        previewReady = true;
        convertBtn.disabled = false;

        updateRangeUI();
      },
      { once: true }
    );
  } catch (err) {
    console.error(err);
    fileStatus.textContent = "发生错误：" + err;
  }
});

startSlider.addEventListener("input", () => {
  if (!previewReady) return;
  updateRangeUI();
  const t = parseFloat(startSlider.value || "0");
  if (isFinite(t)) video.currentTime = t;
});

endSlider.addEventListener("input", () => {
  if (!previewReady) return;
  updateRangeUI();
  const t = parseFloat(endSlider.value || "0");
  if (isFinite(t)) video.currentTime = t;
});

timeSlider.addEventListener("input", () => {
  if (!previewReady) return;
  const t = parseFloat(timeSlider.value || "0");
  if (!isFinite(t)) return;
  timeLabel.textContent = t.toFixed(2) + " s";
  coverStatus.textContent = `封面将在 ${t.toFixed(2)} s 处抓取。`;
  video.currentTime = t;
});

targetLengthInput.addEventListener("input", () => {
  if (!previewReady) return;
  updateRangeUI();
});

autoSpeed.addEventListener("change", () => {
  if (!previewReady) return;
  updateRangeUI();
});

speedInput.addEventListener("input", () => {
  if (!previewReady) return;
  // 手动改倍速时，关闭自动模式
  autoSpeed.checked = false;
  const start = parseFloat(startSlider.value || "0");
  const end = parseFloat(endSlider.value || "0");
  const len = Math.max(0, end - start);
  updateSpeedUI(len);
});

convertBtn.addEventListener("click", async () => {
  if (!sessionId) {
    convertStatus.textContent = "请先上传文件。";
    return;
  }
  if (!previewReady) {
    convertStatus.textContent = "视频尚未准备好。";
    return;
  }

  convertBtn.disabled = true;
  convertStatus.textContent = "正在生成 Motion Photo…";

  try {
    const coverTime = parseFloat(timeSlider.value || "0") || 0;
    const rangeStart = parseFloat(startSlider.value || "0") || 0;
    const rangeEnd = parseFloat(endSlider.value || "0") || 0;
    let speed = parseFloat(speedInput.value || "1");
    if (!isFinite(speed) || speed <= 0) speed = 1;

    const formData = new FormData();
    formData.append("session_id", sessionId);
    formData.append("cover_time", coverTime.toString());
    formData.append("range_start", rangeStart.toString());
    formData.append("range_end", rangeEnd.toString());
    formData.append("speed", speed.toString());

    const resp = await fetch("/convert", {
      method: "POST",
      body: formData,
    });

    if (!resp.ok) {
      const detail = await resp.json().catch(() => ({}));
      convertStatus.textContent =
        "转换失败：" + (detail.detail || resp.statusText);
      convertBtn.disabled = false;
      return;
    }

    const blob = await resp.blob();
    const downloadUrl = URL.createObjectURL(blob);
    const a = document.createElement("a");
    const baseName = (currentFileName || "motion_photo").replace(/\.[^/.]+$/, "");
    a.href = downloadUrl;
    a.download = baseName + "_motion.jpg";
    document.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(downloadUrl);

    convertStatus.textContent = "转换成功，文件已下载。";
  } catch (err) {
    console.error(err);
    convertStatus.textContent = "发生错误：" + err;
  } finally {
    convertBtn.disabled = false;
  }
});