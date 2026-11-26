(() => {
  "use strict";

  const CSRF_TOKEN =
    document.querySelector('meta[name="csrf-token"]')?.getAttribute("content") || "";

  const STATUS_LABELS = {
    ungraded: "未採点",
    graded: "採点済み",
    hold: "保留",
  };

  const GRADE_MARK_LABELS = {
    "": "",
    circle: "◯",
    triangle: "△",
    cross: "×",
  };

  function getStatusDisplay(ans) {
    if (ans.status === "graded" && ans.grade_mark && GRADE_MARK_LABELS[ans.grade_mark]) {
      return {
        text: GRADE_MARK_LABELS[ans.grade_mark],
        pillClass: `status-pill mark-pill-${ans.grade_mark}`,
      };
    }
    return {
      text: STATUS_LABELS[ans.status] || ans.status,
      pillClass: `status-pill status-${ans.status}`,
    };
  }

  function formatAnswerSubScore(ans) {
    if (ans.score !== "") {
      return `${ans.score} / ${ans.max_score}`;
    }
    return "";
  }

  // ---------------------------------------------------------------------------
  // Application State
  // ---------------------------------------------------------------------------
  const state = {
    systemInfo: null,
    projects: [],
    rosters: {},
    expandedSubject: undefined, // undefined = auto, null = all collapsed, string = expanded subject key
    currentProject: null,
    currentProjectDir: "",
    students: [],
    rosterStudents: [],
    submissionStatus: null,
    questions: [],
    presetComments: [],
    activeTab: "projects", // projects | grading | import | questions | export

    // Grading workspace state
    filterQuestionId: "",
    filterStatus: "all",
    sortMode: "by_question",
    answers: [],
    scopeCounts: { total: 0, ungraded: 0, graded: 0, hold: 0 },
    currentAnswerId: null,
    currentPageIndex: 0,
    lastPageByStudent: {},
    rotationByImageId: {},
    currentGradeMark: "",
    pendingTriangleMode: false,
    autoAdvance: localStorage.getItem("lg_auto_advance") !== "false",

    // Draft / Save state (scoped strictly per answerId)
    dirty: false,
    saveState: "idle", // idle | dirty | saving | saved | error
    saveTimer: null,
    saveSeqCounter: 0,
    latestReqSeqByAnswer: {},
    latestAckSeqByAnswer: {},
    inFlightPromiseByAnswer: {},

    // IME composition tracking
    imeComposing: false,

    // Image viewer transform state (display only)
    viewer: {
      scale: 1,
      tx: 0,
      ty: 0,
      rotation: 0,
      naturalWidth: 0,
      naturalHeight: 0,
      dragging: false,
      dragStartX: 0,
      dragStartY: 0,
      dragOrigTx: 0,
      dragOrigTy: 0,
      loadedImgId: null,
    },

    // Import & Mapping state
    images: [],
    imageFilter: "unassigned",
    selectedImageIds: new Set(),
    answerPagesAnswers: [],
    pagesFilterStudentId: "",
    pagesFilterQuestionId: "",
    pagesFilterQuery: "",

    // Home multi-project selection for combined export
    selectedProjectIds: new Set(),

    // Questions editor state
    editingQuestionId: null,
  };

  // ---------------------------------------------------------------------------
  // DOM & Utility Helpers (XSS-safe: never use innerHTML with user strings)
  // ---------------------------------------------------------------------------
  const $ = (id) => document.getElementById(id);

  function clearEl(node) {
    while (node.firstChild) {
      node.removeChild(node.firstChild);
    }
  }

  function el(tag, attrs = {}, children = []) {
    const node = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs)) {
      if (v === undefined || v === null || v === false) continue;
      if (k === "className") {
        node.className = v;
      } else if (k === "text") {
        node.textContent = v;
      } else if (k === "dataset") {
        for (const [dk, dv] of Object.entries(v)) {
          node.dataset[dk] = dv;
        }
      } else if (k.startsWith("on") && typeof v === "function") {
        node.addEventListener(k.slice(2).toLowerCase(), v);
      } else {
        node.setAttribute(k, v === true ? "" : String(v));
      }
    }
    const list = Array.isArray(children) ? children : [children];
    for (const child of list) {
      if (child === null || child === undefined || child === false) continue;
      if (typeof child === "string" || typeof child === "number") {
        node.appendChild(document.createTextNode(String(child)));
      } else {
        node.appendChild(child);
      }
    }
    return node;
  }

  function showToast(message, kind = "info") {
    const container = $("toast-container");
    const cls =
      kind === "error"
        ? "toast toast-error"
        : kind === "success"
        ? "toast toast-success"
        : "toast";
    const t = el("div", { className: cls, text: message });
    container.appendChild(t);
    setTimeout(() => {
      t.remove();
    }, 3600);
  }

  function formatBytes(bytes) {
    if (bytes < 1024) return `${bytes} B`;
    if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
    return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
  }

  function getCurrentAnswer() {
    if (!state.currentAnswerId) return null;
    return state.answers.find((a) => a.id === state.currentAnswerId) || null;
  }

  function getQuestionById(qid) {
    return state.questions.find((q) => q.id === qid) || null;
  }

  // ---------------------------------------------------------------------------
  // API Client
  // ---------------------------------------------------------------------------
  async function apiRequest(url, options = {}) {
    const method = (options.method || "GET").toUpperCase();
    const headers = Object.assign({}, options.headers || {});
    if (["POST", "PUT", "PATCH", "DELETE"].includes(method)) {
      headers["X-CSRF-Token"] = CSRF_TOKEN;
    }
    let body = options.body;
    if (body && !(body instanceof FormData) && typeof body === "object") {
      headers["Content-Type"] = "application/json";
      body = JSON.stringify(body);
    }

    let resp;
    try {
      resp = await fetch(url, {
        method,
        headers,
        body,
        credentials: "same-origin",
      });
    } catch (_networkErr) {
      const err = new Error("ローカルサーバーへ接続できませんでした。サーバーが起動しているか確認してください。");
      err.status = 0;
      throw err;
    }

    const contentType = resp.headers.get("content-type") || "";
    const data = contentType.includes("application/json")
      ? await resp.json().catch(() => ({}))
      : {};

    if (!resp.ok) {
      const err = new Error(data.error || `エラーが発生しました（HTTP ${resp.status}）`);
      err.status = resp.status;
      err.data = data;
      throw err;
    }
    return data;
  }

  // ---------------------------------------------------------------------------
  // Modal Dialog
  // ---------------------------------------------------------------------------
  function openModal({ title, bodyNodes, actions = [] }) {
    $("modal-title").textContent = title;
    const body = $("modal-body");
    const footer = $("modal-footer");
    clearEl(body);
    clearEl(footer);

    const nodes = Array.isArray(bodyNodes) ? bodyNodes : [bodyNodes];
    for (const n of nodes) {
      if (typeof n === "string") {
        body.appendChild(el("p", { text: n }));
      } else if (n) {
        body.appendChild(n);
      }
    }

    if (actions.length === 0) {
      footer.appendChild(
        el("button", {
          className: "btn btn-primary",
          type: "button",
          text: "閉じる",
          onClick: closeModal,
        })
      );
    } else {
      for (const act of actions) {
        footer.appendChild(
          el("button", {
            className: act.className || "btn btn-secondary",
            type: "button",
            text: act.label,
            onClick: () => {
              if (act.onClick) act.onClick();
            },
          })
        );
      }
    }
    $("modal-backdrop").classList.remove("hidden");
  }

  function closeModal() {
    $("modal-backdrop").classList.add("hidden");
  }

  function showConfirmModal({ title, bodyNodes, confirmLabel = "続行", confirmClass = "btn btn-primary" }) {
    return new Promise((resolve) => {
      openModal({
        title,
        bodyNodes,
        actions: [
          {
            label: "キャンセル",
            className: "btn btn-secondary",
            onClick: () => {
              closeModal();
              resolve(false);
            },
          },
          {
            label: confirmLabel,
            className: confirmClass,
            onClick: () => {
              closeModal();
              resolve(true);
            },
          },
        ],
      });
    });
  }

  // ---------------------------------------------------------------------------
  // View / Tab Switching (with mandatory unsaved-changes flush)
  // ---------------------------------------------------------------------------
  function setActiveView(tabName) {
    state.activeTab = tabName;
    const views = {
      projects: $("view-projects"),
      grading: $("view-grading"),
      import: $("view-import"),
      questions: $("view-questions"),
      export: $("view-export"),
    };
    for (const [k, node] of Object.entries(views)) {
      node.classList.toggle("active", k === tabName);
    }
    document.querySelectorAll(".nav-tab").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.tab === tabName);
    });
  }

  async function switchTab(tabName) {
    if (state.activeTab === "grading" && tabName !== "grading") {
      const ok = await flushPendingSave();
      if (!ok) {
        showToast("未保存の採点内容を保存できないため画面移動を中止しました。", "error");
        return;
      }
    }
    setActiveView(tabName);
    if (!state.currentProject) return;

    if (tabName === "grading") {
      await loadGradingAnswers({ keepCurrentId: state.currentAnswerId });
    } else if (tabName === "import") {
      await refreshImportView();
    } else if (tabName === "questions") {
      renderQuestionsView();
    } else if (tabName === "export") {
      await refreshExportView();
    }
  }

  // ---------------------------------------------------------------------------
  // Projects Home
  // ---------------------------------------------------------------------------
  async function loadSystemInfo() {
    try {
      state.systemInfo = await apiRequest("/api/system/info");
      $("home-data-dir").textContent = state.systemInfo.data_dir;
    } catch (err) {
      $("home-data-dir").textContent = "取得失敗";
      showToast(err.message, "error");
    }
  }

  async function loadProjectsList() {
    const container = $("project-list");
    clearEl(container);
    container.appendChild(el("div", { className: "empty-state", text: "読み込み中..." }));
    try {
      const res = await apiRequest("/api/projects");
      state.projects = res.projects || [];
      state.rosters = res.rosters || {};
      renderProjectList();
    } catch (err) {
      clearEl(container);
      container.appendChild(el("div", { className: "inline-error", text: err.message }));
    }
  }

  const NATURAL_COLLATOR = new Intl.Collator("ja", { numeric: true, sensitivity: "base" });

  function updateCombinedExportBarUI() {
    const count = state.selectedProjectIds.size;
    $("selected-project-count").textContent =
      count > 0
        ? `${count}件選択中（課題名の自然順で列が並びます）`
        : "0件選択中（各科目の「まとめてXLSX」またはチェックボックスで選択）";
    $("btn-combined-xlsx").disabled = count === 0;
    $("btn-combined-csv-sum").disabled = count === 0;
    $("btn-combined-csv-det").disabled = count === 0;
  }

  async function doCombinedExport(format, mode = "summary", explicitIds = null) {
    const ids = explicitIds ? [...explicitIds] : [...state.selectedProjectIds];
    if (ids.length === 0) return;
    try {
      const res = await apiRequest("/api/projects/combined-export", {
        method: "POST",
        body: { project_ids: ids, format, mode },
      });
      const exp = res.export;
      const box = $("combined-export-result");
      clearEl(box);
      box.classList.remove("hidden");

      const warn = exp.warnings || {};
      const warnParts = [];
      if (warn.total_ungraded > 0) warnParts.push(`未採点 ${warn.total_ungraded}件`);
      if (warn.total_hold > 0) warnParts.push(`保留 ${warn.total_hold}件`);
      if (warn.total_unassigned_images > 0) warnParts.push(`未割当画像 ${warn.total_unassigned_images}枚`);

      box.appendChild(
        el("div", {}, [
          el("strong", {
            text: `まとめファイルを作成しました（${exp.project_count}課題 / ${exp.student_count}名 / ${formatBytes(exp.size_bytes)}）`,
          }),
          el("div", { className: "small", text: `対象: ${exp.project_names.join("、")}` }),
          warnParts.length > 0
            ? el("div", {
                className: "small",
                text: `※ 選択課題内に ${warnParts.join("・")} があります（該当回の合計は空欄にし未確定メモへ記載しました）。`,
              })
            : null,
          el("div", { className: "small", text: `保存先: ${exp.path}` }),
          el("div", { style: "margin-top:6px;" }, [
            el("a", {
              className: "btn btn-sm btn-primary",
              href: exp.download_url,
              download: exp.filename,
              text: `${exp.filename} をダウンロード`,
            }),
          ]),
        ])
      );
      showToast("まとめファイルを出力しました。", "success");
    } catch (err) {
      showToast(err.message, "error");
    }
  }

  function populateSubjectSuggestions() {
    const dl = $("subject-suggestions");
    if (!dl) return;
    clearEl(dl);
    const names = [
      ...new Set(
        state.projects
          .map((p) => (p.subject_name || "").trim())
          .filter((s) => s.length > 0)
      ),
    ].sort((a, b) => NATURAL_COLLATOR.compare(a, b));
    for (const s of names) {
      dl.appendChild(el("option", { value: s }));
    }
  }

  function openEditProjectModal(p) {
    const inpSubject = el("input", {
      type: "text",
      value: p.subject_name || "",
      list: "subject-suggestions",
      placeholder: "例: 線形代数（空欄なら未分類）",
    });
    const inpName = el("input", {
      type: "text",
      value: p.name || "",
      placeholder: "例: 第1回小テスト",
    });
    const form = el("div", { className: "stack-form" }, [
      el("label", {}, ["科目名（任意）", inpSubject]),
      el("label", {}, ["課題名（必須）", inpName]),
    ]);
    openModal({
      title: "科目・課題名の編集",
      bodyNodes: form,
      actions: [
        { label: "キャンセル", className: "btn btn-secondary", onClick: closeModal },
        {
          label: "保存",
          className: "btn btn-primary",
          onClick: async () => {
            const newName = inpName.value.trim();
            if (!newName) {
              showToast("課題名を入力してください。", "error");
              return;
            }
            try {
              const res = await apiRequest(
                `/api/projects/${encodeURIComponent(p.id)}`,
                {
                  method: "PATCH",
                  body: {
                    subject_name: inpSubject.value.trim(),
                    name: newName,
                  },
                }
              );
              if (state.currentProject && state.currentProject.id === p.id) {
                state.currentProject = res.project;
                updateProjectHeaderUI();
              }
              state.expandedSubject = (res.project.subject_name || "").trim();
              try {
                localStorage.setItem("lg_expanded_subject", state.expandedSubject);
              } catch (_e) {
                // Ignore storage quota errors
              }
              closeModal();
              await loadProjectsList();
              showToast("科目・課題名を更新しました。", "success");
            } catch (err) {
              showToast(err.message, "error");
            }
          },
        },
      ],
    });
  }

  async function handleDeleteProject(p) {
    const label = p.subject_name ? `${p.subject_name} / ${p.name}` : p.name;
    const ok = await showConfirmModal({
      title: "課題の削除確認",
      bodyNodes: [
        el("p", {
          text: `「${label}」を完全に削除します。この課題内の答案画像コピー・採点結果・模範解答・バックアップがすべて削除されます。よろしいですか？`,
        }),
        el("p", {
          className: "muted small",
          text: "※ 元のZIPやPC上の元ファイルは削除されません。",
        }),
      ],
      confirmLabel: "完全に削除する",
      confirmClass: "btn btn-danger",
    });
    if (!ok) return;

    try {
      await apiRequest(`/api/projects/${encodeURIComponent(p.id)}`, {
        method: "DELETE",
      });
      state.selectedProjectIds.delete(p.id);
      if (state.currentProject && state.currentProject.id === p.id) {
        state.currentProject = null;
        state.currentProjectDir = "";
        updateProjectHeaderUI();
      }
      await loadProjectsList();
      showToast(`課題「${p.name}」を削除しました。`, "success");
    } catch (err) {
      showToast(err.message, "error");
    }
  }

  async function openSubjectRosterModal(subjectName, { onSaved = null } = {}) {
    const normSubject = (subjectName || "").trim();
    const subjectLabel = normSubject || "未分類";

    let roster;
    try {
      const res = await apiRequest(
        `/api/rosters?subject_name=${encodeURIComponent(normSubject)}`
      );
      roster = res.roster || { subject_name: normSubject, students: [], count: 0 };
    } catch (err) {
      showToast(err.message, "error");
      return;
    }

    let currentStudents = (roster.students || []).map((s) => ({
      student_number: s.student_number || "",
      full_name: s.full_name || "",
    }));

    const countLabel = el("strong");
    const btnClearAll = el("button", {
      type: "button",
      className: "btn btn-xs btn-danger",
      text: "名簿を全削除",
    });
    const listWrap = el("div", { className: "roster-preview-box" });

    const inpAddNum = el("input", {
      type: "text",
      placeholder: "学籍番号（必須・例: 24FI070）",
      style: "width: 170px;",
    });
    const inpAddName = el("input", {
      type: "text",
      placeholder: "氏名（任意・例: 山田太郎）",
    });

    const pasteArea = el("textarea", {
      rows: 6,
      style: "width:100%; font-family:monospace;",
      placeholder: "Excel や WebClass のメンバーリストをそのまま貼り付けできます（列の順番も自動判別）\n例:\nusername\tuser_id\tcourse_perm\n山田太郎\t24FI070\t学生\nまたは:\n24FI070\t山田太郎",
    });

    const fileInp = el("input", {
      type: "file",
      accept: ".csv,.tsv,.txt,.xlsx",
    });

    const syncPasteArea = () => {
      pasteArea.value = currentStudents
        .map((s) => (s.full_name ? `${s.student_number}\t${s.full_name}` : s.student_number))
        .join("\n");
    };

    const notifyBackgroundViews = async (rostersMap) => {
      if (rostersMap) state.rosters = rostersMap;
      if (state.activeTab === "projects") {
        renderProjectList();
      }
      if (onSaved) {
        await onSaved();
      }
    };

    const persistStudents = async (nextStudents, toastMsg) => {
      try {
        if (nextStudents.length === 0) {
          const delRes = await apiRequest(
            `/api/rosters?subject_name=${encodeURIComponent(normSubject)}`,
            { method: "DELETE" }
          );
          currentStudents = [];
          renderRosterTable();
          syncPasteArea();
          await notifyBackgroundViews(delRes.rosters);
          showToast(toastMsg || `「${subjectLabel}」の名簿を空にしました。`, "success");
          return true;
        }
        const saveRes = await apiRequest("/api/rosters", {
          method: "PUT",
          body: { subject_name: normSubject, students: nextStudents },
        });
        currentStudents = (saveRes.roster?.students || []).map((s) => ({
          student_number: s.student_number || "",
          full_name: s.full_name || "",
        }));
        renderRosterTable();
        syncPasteArea();
        await notifyBackgroundViews(saveRes.rosters);
        if (toastMsg) showToast(toastMsg, "success");
        return true;
      } catch (err) {
        showToast(err.message, "error");
        return false;
      }
    };

    const renderRosterTable = () => {
      countLabel.textContent = `登録済みの名簿（${currentStudents.length}名）`;
      btnClearAll.classList.toggle("hidden", currentStudents.length === 0);
      clearEl(listWrap);

      if (currentStudents.length === 0) {
        listWrap.appendChild(
          el("div", {
            className: "muted small",
            style: "padding:10px;",
            text: "まだ名簿が登録されていません。下のフォームから1名ずつ追加するか、コピペ・ファイルで一括登録してください。",
          })
        );
        return;
      }

      const tbody = el("tbody");
      currentStudents.forEach((s, idx) => {
        tbody.appendChild(
          el("tr", {}, [
            el("td", { text: s.student_number }),
            el("td", { text: s.full_name || "-" }),
            el("td", { style: "width:64px; text-align:right;" }, [
              el("button", {
                type: "button",
                className: "btn btn-xs btn-ghost",
                text: "削除",
                title: `${s.student_number} を名簿から削除`,
                onClick: async () => {
                  const next = currentStudents.filter((_, i) => i !== idx);
                  await persistStudents(next, `${s.student_number} を名簿から削除しました。`);
                },
              }),
            ]),
          ])
        );
      });

      listWrap.appendChild(
        el("table", { className: "preview-table", style: "margin-top:0;" }, [
          el("thead", {}, [
            el("tr", {}, [
              el("th", { text: "学籍番号" }),
              el("th", { text: "氏名" }),
              el("th", { text: "", style: "width:64px;" }),
            ]),
          ]),
          tbody,
        ])
      );
    };

    btnClearAll.addEventListener("click", async () => {
      await persistStudents([], `「${subjectLabel}」の名簿を削除しました。`);
    });

    const addOneForm = el(
      "form",
      {
        className: "inline-form",
        style: "margin-bottom:0; align-items:center;",
        onSubmit: async (e) => {
          e.preventDefault();
          const num = inpAddNum.value.trim();
          const name = inpAddName.value.trim();
          if (!num) {
            showToast("学籍番号を入力してください。", "error");
            inpAddNum.focus();
            return;
          }
          const normKey = num.toLowerCase();
          const existingIdx = currentStudents.findIndex(
            (s) => s.student_number.toLowerCase() === normKey
          );
          const next = currentStudents.map((s) => Object.assign({}, s));
          let msg;
          if (existingIdx >= 0) {
            next[existingIdx].full_name = name || next[existingIdx].full_name;
            msg = `${next[existingIdx].student_number} の情報を更新しました。`;
          } else {
            next.push({ student_number: num, full_name: name });
            msg = `${num} を名簿に追加しました。`;
          }
          const ok = await persistStudents(next, msg);
          if (ok) {
            inpAddNum.value = "";
            inpAddName.value = "";
            inpAddNum.focus();
          }
        },
      },
      [
        inpAddNum,
        inpAddName,
        el("button", { type: "submit", className: "btn btn-primary btn-sm", text: "1名追加" }),
      ]
    );

    renderRosterTable();
    syncPasteArea();

    const sections = [
      el("div", { className: "roster-section-box" }, [
        el("div", { className: "card-header-row", style: "margin-bottom:0;" }, [
          countLabel,
          btnClearAll,
        ]),
        listWrap,
        addOneForm,
      ]),
      el("div", { className: "roster-section-box" }, [
        el("strong", { text: "一括登録1: Excel / WebClass / CSV からコピペ" }),
        el("div", {
          className: "muted small",
          text: "タブ・カンマ・スペース区切りに対応。「氏名→学籍番号」の逆順や WebClass の username / user_id / course_perm 形式も自動で列を判別します（教員・TA・管理者行は自動除外）。",
        }),
        pasteArea,
        el("div", { className: "form-actions" }, [
          el("button", {
            type: "button",
            className: "btn btn-primary btn-sm",
            text: "貼り付け内容で名簿を上書き保存",
            onClick: async () => {
              const txt = pasteArea.value.trim();
              if (!txt) {
                showToast("名簿データを入力してください。", "error");
                return;
              }
              try {
                const saveRes = await apiRequest("/api/rosters", {
                  method: "PUT",
                  body: { subject_name: normSubject, text: txt },
                });
                currentStudents = (saveRes.roster?.students || []).map((s) => ({
                  student_number: s.student_number || "",
                  full_name: s.full_name || "",
                }));
                renderRosterTable();
                syncPasteArea();
                await notifyBackgroundViews(saveRes.rosters);
                showToast(
                  `「${subjectLabel}」の名簿を保存しました（${saveRes.roster.count}名）。`,
                  "success"
                );
              } catch (err) {
                showToast(err.message, "error");
              }
            },
          }),
        ]),
      ]),
      el("div", { className: "roster-section-box" }, [
        el("strong", { text: "一括登録2: CSV / XLSX ファイルから読み込む" }),
        el("div", {
          className: "muted small",
          text: "WebClass / Moodle / Excel の名簿ファイル（CSV / XLSX）から学籍番号・氏名列を自動認識して登録します。",
        }),
        el("div", { className: "inline-form", style: "margin-bottom:0; align-items:center;" }, [
          fileInp,
          el("button", {
            type: "button",
            className: "btn btn-secondary btn-sm",
            text: "ファイルを読み込んで保存",
            onClick: async () => {
              const f = fileInp.files?.[0];
              if (!f) {
                showToast("CSV または XLSX ファイルを選択してください。", "error");
                return;
              }
              const fd = new FormData();
              fd.append("subject_name", normSubject);
              fd.append("file", f);
              try {
                const upRes = await apiRequest("/api/rosters/upload", {
                  method: "POST",
                  body: fd,
                });
                fileInp.value = "";
                currentStudents = (upRes.roster?.students || []).map((s) => ({
                  student_number: s.student_number || "",
                  full_name: s.full_name || "",
                }));
                renderRosterTable();
                syncPasteArea();
                await notifyBackgroundViews(upRes.rosters);
                showToast(
                  `「${subjectLabel}」の名簿を読み込みました（${upRes.roster.count}名）。`,
                  "success"
                );
              } catch (err) {
                showToast(err.message, "error");
              }
            },
          }),
        ]),
      ]),
    ];

    openModal({
      title: `科目名簿の管理 — ${subjectLabel}`,
      bodyNodes: el("div", { className: "roster-modal-sections" }, sections),
      actions: [{ label: "閉じる", className: "btn btn-secondary", onClick: closeModal }],
    });
  }

  function renderProjectList() {
    const container = $("project-list");
    clearEl(container);
    populateSubjectSuggestions();

    // Prune selection to existing projects
    const existingIds = new Set(state.projects.map((p) => p.id));
    for (const id of [...state.selectedProjectIds]) {
      if (!existingIds.has(id)) state.selectedProjectIds.delete(id);
    }
    updateCombinedExportBarUI();

    if (state.projects.length === 0) {
      container.appendChild(
        el("div", {
          className: "empty-state",
          text: "課題がまだありません。右のフォームから新規作成してください。",
        })
      );
      return;
    }

    // Group assignments by subject_name (named subjects sorted naturally, unnamed "未分類" last)
    const groupsMap = new Map();
    for (const p of state.projects) {
      const key = (p.subject_name || "").trim();
      if (!groupsMap.has(key)) groupsMap.set(key, []);
      groupsMap.get(key).push(p);
    }
    const subjectKeys = [...groupsMap.keys()].sort((a, b) => {
      if (a === "" && b === "") return 0;
      if (a === "") return 1;
      if (b === "") return -1;
      return NATURAL_COLLATOR.compare(a, b);
    });

    // Resolve initial / persisted expanded subject cleanly
    if (state.expandedSubject === undefined) {
      const savedSubj = localStorage.getItem("lg_expanded_subject");
      if (savedSubj !== null && groupsMap.has(savedSubj)) {
        state.expandedSubject = savedSubj;
      } else if (subjectKeys.length === 1) {
        state.expandedSubject = subjectKeys[0];
      } else {
        state.expandedSubject = null;
      }
    } else if (state.expandedSubject !== null && !groupsMap.has(state.expandedSubject)) {
      state.expandedSubject = subjectKeys.length === 1 ? subjectKeys[0] : null;
    }

    for (const key of subjectKeys) {
      const items = groupsMap
        .get(key)
        .slice()
        .sort((a, b) => NATURAL_COLLATOR.compare(a.name, b.name));
      const groupTitle = key || "未分類";
      const isExpanded = state.expandedSubject === key;
      const nonDemoItems = items.filter((x) => !x.is_demo);
      const exportTargets = (nonDemoItems.length > 0 ? nonDemoItems : items).map((x) => x.id);
      const allGroupSelected = exportTargets.every((id) => state.selectedProjectIds.has(id));
      const selectedInGroup = items.filter((x) => state.selectedProjectIds.has(x.id)).length;

      let itemsWrap = null;
      if (isExpanded) {
        itemsWrap = el("div", { className: "subject-group-items" });
        for (const p of items) {
          const st = p.stats || {};
          const chk = el("input", {
            type: "checkbox",
            className: "project-select-chk",
            checked: state.selectedProjectIds.has(p.id),
            title: "まとめ出力の対象に含める",
            onChange: (e) => {
              if (e.target.checked) {
                state.selectedProjectIds.add(p.id);
              } else {
                state.selectedProjectIds.delete(p.id);
              }
              renderProjectList();
            },
          });
          const titleRow = el("div", { className: "project-item-title" }, [
            el("span", { text: p.name }),
            p.is_demo ? el("span", { className: "badge badge-demo", text: "デモ用" }) : null,
          ]);
          const metaText = `満点 ${p.total_max_score || "20"}点 / 答案: ${st.total_answers || 0}件（採点済 ${st.graded || 0} / 未採点 ${st.ungraded || 0} / 保留 ${st.hold || 0}） / 画像: ${st.images || 0}枚（未割当 ${st.unassigned_images || 0}） / 更新: ${p.updated_at}`;
          const item = el("div", { className: "project-item" }, [
            el("div", { className: "project-item-left" }, [
              chk,
              el("div", {}, [
                titleRow,
                el("div", { className: "project-item-meta", text: metaText }),
              ]),
            ]),
            el("div", { className: "project-item-actions" }, [
              el("button", {
                className: "btn btn-primary btn-sm",
                type: "button",
                text: "開く",
                onClick: () => openProject(p.id),
              }),
              el("button", {
                className: "btn btn-ghost btn-xs",
                type: "button",
                text: "編集",
                onClick: () => openEditProjectModal(p),
              }),
              el("button", {
                className: "btn btn-ghost btn-xs",
                type: "button",
                text: "削除",
                onClick: () => handleDeleteProject(p),
              }),
            ]),
          ]);
          itemsWrap.appendChild(item);
        }
      }

      const headerEl = el(
        "div",
        {
          className: "subject-group-header",
          role: "button",
          tabindex: "0",
          "aria-expanded": isExpanded ? "true" : "false",
          onClick: () => {
            state.expandedSubject = isExpanded ? null : key;
            try {
              if (state.expandedSubject !== null) {
                localStorage.setItem("lg_expanded_subject", state.expandedSubject);
              } else {
                localStorage.removeItem("lg_expanded_subject");
              }
            } catch (_e) {
              // Ignore storage quota errors
            }
            if (state.expandedSubject !== null && $("new-project-subject")) {
              $("new-project-subject").value = state.expandedSubject;
            }
            renderProjectList();
          },
        },
        [
          el("div", { className: "subject-group-title" }, [
            el("span", {
              className: "subject-chevron",
              text: isExpanded ? "▼" : "▶",
            }),
            el("span", { text: groupTitle }),
            el("span", { className: "badge", text: `${items.length}課題` }),
            selectedInGroup > 0
              ? el("span", { className: "badge badge-assigned", text: `${selectedInGroup}件選択中` })
              : null,
          ]),
          el("div", { className: "subject-group-actions" }, [
            el("button", {
              className: "btn btn-xs btn-secondary",
              type: "button",
              text:
                (state.rosters[key] || 0) > 0
                  ? `名簿 (${state.rosters[key]}名)`
                  : "名簿登録",
              onClick: (e) => {
                e.stopPropagation();
                openSubjectRosterModal(key);
              },
            }),
            el("button", {
              className: "btn btn-xs btn-secondary",
              type: "button",
              text: allGroupSelected ? "選択解除" : "この科目を選択",
              onClick: (e) => {
                e.stopPropagation();
                if (allGroupSelected) {
                  for (const id of exportTargets) state.selectedProjectIds.delete(id);
                } else {
                  for (const id of exportTargets) state.selectedProjectIds.add(id);
                }
                renderProjectList();
              },
            }),
            el("button", {
              className: "btn btn-xs btn-primary",
              type: "button",
              text: "まとめてXLSX出力",
              onClick: (e) => {
                e.stopPropagation();
                doCombinedExport("xlsx", "summary", exportTargets);
              },
            }),
          ]),
        ]
      );

      const groupEl = el(
        "div",
        { className: `subject-group${isExpanded ? " expanded" : ""}` },
        [headerEl, itemsWrap]
      );
      container.appendChild(groupEl);
    }
  }

  async function openProject(projectId, initialTab = null) {
    try {
      const res = await apiRequest(`/api/projects/${encodeURIComponent(projectId)}`);
      state.currentProject = res.project;
      state.currentProjectDir = res.project_dir || "";
      state.students = res.students || [];
      state.rosterStudents = res.roster_students || [];
      state.submissionStatus = null;
      state.questions = res.questions || [];
      state.presetComments = res.preset_comments || [];
      state.expandedSubject = (res.project.subject_name || "").trim();
      try {
        localStorage.setItem("lg_expanded_subject", state.expandedSubject);
      } catch (_e) {
        // Ignore storage quota errors
      }
      state.currentAnswerId = null;
      state.currentPageIndex = 0;
      try {
        const rawPages = localStorage.getItem(`lg_last_page_${res.project.id}`);
        state.lastPageByStudent = rawPages ? JSON.parse(rawPages) : {};
      } catch (_e) {
        state.lastPageByStudent = {};
      }
      try {
        const rawRots = sessionStorage.getItem(`lg_rotations_${res.project.id}`);
        state.rotationByImageId = rawRots ? JSON.parse(rawRots) : {};
      } catch (_e) {
        state.rotationByImageId = {};
      }
      state.filterQuestionId = "";
      state.filterStatus = "all";
      state.sortMode = "by_question";
      state.dirty = false;
      state.saveState = "idle";
      state.selectedImageIds.clear();
      state.answerPagesAnswers = [];
      state.pagesFilterStudentId = "";
      state.pagesFilterQuestionId = "";
      state.pagesFilterQuery = "";
      if ($("pages-filter-query")) $("pages-filter-query").value = "";
      state.editingQuestionId = null;

      // Clear transient per-project UI panels so previous project reports never leak into another project
      if ($("import-report")) {
        clearEl($("import-report"));
        $("import-report").classList.add("hidden");
      }
      if ($("import-files-input")) {
        $("import-files-input").value = "";
      }
      if ($("import-progress")) {
        $("import-progress").classList.add("hidden");
      }
      if ($("export-result")) {
        clearEl($("export-result"));
        $("export-result").classList.add("hidden");
      }
      if ($("backup-result")) {
        clearEl($("backup-result"));
        $("backup-result").classList.add("hidden");
      }

      updateProjectHeaderUI();
      populateGradingQuestionFilter();
      renderPresetChips();

      const targetTab =
        initialTab ||
        (res.project.stats.total_answers > 0
          ? "grading"
          : res.questions.length === 0
          ? "questions"
          : "import");
      await switchTab(targetTab);
    } catch (err) {
      showToast(err.message, "error");
    }
  }

  function updateProjectHeaderUI() {
    const p = state.currentProject;
    if (!p) {
      $("current-project-title").textContent = "課題未選択";
      $("demo-badge").classList.add("hidden");
      $("demo-banner").classList.add("hidden");
      $("main-nav").classList.add("hidden");
      return;
    }
    $("current-project-title").textContent = p.subject_name
      ? `${p.subject_name} / ${p.name}`
      : p.name;
    $("demo-badge").classList.toggle("hidden", !p.is_demo);
    $("demo-banner").classList.toggle("hidden", !p.is_demo);
    $("main-nav").classList.remove("hidden");
  }

  // ---------------------------------------------------------------------------
  // Grading Workspace: Data Loading & Rendering
  // ---------------------------------------------------------------------------
  function populateGradingQuestionFilter() {
    const sel = $("filter-question");
    const prev = state.filterQuestionId;
    clearEl(sel);
    sel.appendChild(el("option", { value: "", text: "すべての設問" }));
    for (const q of state.questions) {
      sel.appendChild(
        el("option", { value: q.id, text: `${q.name}（満点 ${q.max_score}）` })
      );
    }
    if (prev && state.questions.some((q) => q.id === prev)) {
      sel.value = prev;
    } else {
      state.filterQuestionId = "";
      sel.value = "";
    }
  }

  async function loadGradingAnswers({ keepCurrentId = null } = {}) {
    if (!state.currentProject) return;
    const params = new URLSearchParams();
    if (state.filterQuestionId) params.set("question_id", state.filterQuestionId);
    if (state.filterStatus && state.filterStatus !== "all") {
      params.set("status", state.filterStatus);
    }
    params.set("sort_mode", state.sortMode);

    const listEl = $("answer-list");
    clearEl(listEl);
    listEl.appendChild(el("div", { className: "empty-state", text: "読み込み中..." }));

    try {
      const res = await apiRequest(
        `/api/projects/${encodeURIComponent(state.currentProject.id)}/answers?${params.toString()}`
      );
      state.answers = res.answers || [];
      state.scopeCounts = res.scope_counts || { total: 0, ungraded: 0, graded: 0, hold: 0 };
      if (res.stats && state.currentProject) {
        state.currentProject.stats = res.stats;
      }

      renderGradingProgress();
      renderAnswerList();

      let nextId = null;
      if (keepCurrentId && state.answers.some((a) => a.id === keepCurrentId)) {
        nextId = keepCurrentId;
      } else if (state.answers.length > 0) {
        nextId = state.answers[0].id;
      }
      selectAnswerLocal(nextId);
    } catch (err) {
      clearEl(listEl);
      listEl.appendChild(el("div", { className: "inline-error", text: err.message }));
    }
  }

  function renderGradingProgress() {
    const sc = state.scopeCounts;
    const filteredCount = state.answers.length;
    const scopeLabel = state.filterQuestionId ? "選択設問" : "この課題全体";
    $("grading-progress").textContent =
      `表示中 ${filteredCount}件 ｜ ${scopeLabel}: 採点済 ${sc.graded} / 全 ${sc.total}件（未採点 ${sc.ungraded}・保留 ${sc.hold}）`;

    const unassigned = state.currentProject?.stats?.unassigned_images || 0;
    const alertBtn = $("btn-unassigned-alert");
    if (unassigned > 0) {
      alertBtn.textContent = `未割当画像 ${unassigned}枚`;
      alertBtn.classList.remove("hidden");
    } else {
      alertBtn.classList.add("hidden");
    }
  }

  function renderAnswerList() {
    const listEl = $("answer-list");
    clearEl(listEl);
    if (state.answers.length === 0) {
      listEl.appendChild(
        el("div", {
          className: "empty-state",
          text: "条件に一致する答案がありません。",
        })
      );
      return;
    }

    for (const ans of state.answers) {
      const isActive = ans.id === state.currentAnswerId;
      const disp = getStatusDisplay(ans);
      const scoreText = formatAnswerSubScore(ans);
      const row = el(
        "button",
        {
          type: "button",
          className: `answer-row${isActive ? " active" : ""}`,
          dataset: { answerId: ans.id },
          onClick: () => handleSelectAnswerClick(ans.id),
        },
        [
          el("div", { className: "answer-row-top" }, [
            el("span", { className: "answer-row-student", text: ans.student_label }),
            el("span", {
              className: disp.pillClass,
              text: disp.text,
            }),
          ]),
          el("div", { className: "answer-row-sub" }, [
            el("span", { text: `${ans.question_name}（${ans.page_count}頁）` }),
            el("span", { text: scoreText }),
          ]),
        ]
      );
      listEl.appendChild(row);
    }
  }

  function updateAnswerRowInList(answer) {
    const btn = $("answer-list").querySelector(`[data-answer-id="${CSS.escape(answer.id)}"]`);
    if (!btn) return;
    const disp = getStatusDisplay(answer);
    const pill = btn.querySelector(".status-pill");
    if (pill) {
      pill.className = disp.pillClass;
      pill.textContent = disp.text;
    }
    const subSpans = btn.querySelectorAll(".answer-row-sub span");
    if (subSpans[1]) {
      subSpans[1].textContent = formatAnswerSubScore(answer);
    }
  }

  function updateMarkButtonsUI(status, gradeMark, disabled = false) {
    for (const mark of ["circle", "triangle", "cross"]) {
      const btn = $(`btn-mark-${mark}`);
      if (!btn) continue;
      btn.disabled = disabled;
      btn.classList.toggle("active", !disabled && status === "graded" && gradeMark === mark);
    }
    const holdBtn = $("btn-mark-hold");
    if (holdBtn) {
      holdBtn.disabled = disabled;
      holdBtn.classList.toggle("active", !disabled && status === "hold");
    }
  }

  function rememberStudentPage(studentId, pageIndex, imageId) {
    if (!studentId || !state.currentProject) return;
    state.lastPageByStudent[studentId] = { pageIndex, imageId: imageId || null };
    try {
      localStorage.setItem(
        `lg_last_page_${state.currentProject.id}`,
        JSON.stringify(state.lastPageByStudent)
      );
    } catch (_e) {
      // Ignore storage quota errors cleanly
    }
  }

  function resolveInitialPageIndex(ans) {
    const pages = ans?.images || [];
    if (pages.length <= 1) return 0;
    const saved = state.lastPageByStudent[ans.student_id];
    if (!saved) return 0;
    if (saved.imageId) {
      const byId = pages.findIndex((p) => p.id === saved.imageId);
      if (byId >= 0) return byId;
    }
    if (typeof saved.pageIndex === "number") {
      return Math.max(0, Math.min(saved.pageIndex, pages.length - 1));
    }
    return 0;
  }

  function selectAnswerLocal(answerId) {
    state.currentAnswerId = answerId;
    state.dirty = false;
    clearTimeout(state.saveTimer);
    state.saveTimer = null;

    // Highlight active row
    $("answer-list").querySelectorAll(".answer-row").forEach((r) => {
      const active = r.dataset.answerId === answerId;
      r.classList.toggle("active", active);
      if (active) {
        r.scrollIntoView({ block: "nearest" });
      }
    });

    const ans = getCurrentAnswer();
    if (!ans) {
      state.currentPageIndex = 0;
      renderEmptyGradingState();
      return;
    }

    state.currentPageIndex = resolveInitialPageIndex(ans);
    setSaveIndicator("saved", "保存済み");
    renderRubricForQuestion(ans.question_id);
    populateGradeForm(ans);
    renderViewerForCurrentAnswer();
    updateNavButtons();
  }

  function setTriangleBoxActive(active) {
    const box = $("score-input-box");
    const btn = $("btn-confirm-score");
    const lbl = $("grade-score-label");
    if (box) box.classList.toggle("score-row-triangle-active", active);
    if (btn) btn.classList.toggle("hidden", !active);
    if (lbl) lbl.textContent = active ? "部分点（△）" : "得点";
  }

  function renderEmptyGradingState() {
    $("meta-student").textContent = "-";
    $("meta-question").textContent = "-";
    $("meta-page").textContent = "ページ - / -";
    $("meta-filename").textContent = "-";
    $("viewer-transform").classList.add("hidden");
    $("viewer-placeholder").classList.remove("hidden");
    $("viewer-placeholder").textContent =
      state.answers.length === 0
        ? "表示する答案がありません。「取り込み・対応付け」で画像を学生・設問へ割り当ててください。"
        : "答案を選択してください";

    $("rubric-q-title").textContent = "模範解答・採点基準";
    $("rubric-model-answer").textContent = "（答案未選択）";
    $("rubric-criteria").textContent = "（答案未選択）";
    $("rubric-prompt-wrap").classList.add("hidden");
    $("rubric-refinfo-wrap").classList.add("hidden");
    $("rubric-refimgs-wrap").classList.add("hidden");

    state.currentGradeMark = "";
    state.pendingTriangleMode = false;
    $("grade-score").value = "";
    $("grade-score").disabled = true;
    $("grade-comment").value = "";
    $("grade-comment").disabled = true;
    $("grade-max-score").textContent = "/ -";
    $("mark-circle-pts").textContent = "満点";
    $("grade-status-badge").className = "status-pill status-ungraded";
    $("grade-status-badge").textContent = "-";
    $("btn-reset-ungraded").classList.add("hidden");
    $("grade-error").classList.add("hidden");
    setTriangleBoxActive(false);
    updateMarkButtonsUI("ungraded", "", true);
    setSaveIndicator("idle", "待機中");
    updateNavButtons();
  }

  function syncCommentDrawerUI(commentText) {
    const details = $("comment-details");
    const summary = $("comment-summary");
    if (!details || !summary) return;
    const trimmed = (commentText || "").trim();
    if (trimmed) {
      const preview = trimmed.replace(/\s+/g, " ").slice(0, 28);
      summary.textContent = `コメントあり: ${preview}${trimmed.length > 28 ? "…" : ""}`;
    } else {
      summary.textContent = "コメント（必要なときだけ開く）";
    }
  }

  function populateGradeForm(ans) {
    state.currentGradeMark = ans.grade_mark || "";
    state.pendingTriangleMode = false;
    $("grade-score").disabled = false;
    $("grade-comment").disabled = false;

    $("grade-score").value = ans.score;
    $("grade-comment").value = ans.comment || "";
    syncCommentDrawerUI(ans.comment || "");
    if ($("comment-details")) {
      $("comment-details").open = Boolean((ans.comment || "").trim());
    }
    $("grade-max-score").textContent = `/ ${ans.max_score}`;
    $("mark-circle-pts").textContent = `${ans.max_score}点`;

    const disp = getStatusDisplay(ans);
    const badge = $("grade-status-badge");
    badge.className = disp.pillClass;
    badge.textContent = disp.text;
    $("btn-reset-ungraded").classList.toggle("hidden", ans.status === "ungraded");
    $("grade-error").classList.add("hidden");
    $("grade-error").textContent = "";
    setTriangleBoxActive(ans.status === "graded" && ans.grade_mark === "triangle");
    updateMarkButtonsUI(ans.status, state.currentGradeMark, false);
  }

  function renderRubricForQuestion(questionId) {
    const q = getQuestionById(questionId);
    if (!q) {
      $("rubric-q-title").textContent = "模範解答・採点基準";
      $("rubric-model-wrap").classList.remove("hidden");
      $("rubric-model-answer").textContent = "（設問情報なし）";
      $("rubric-criteria-wrap").classList.add("hidden");
      return;
    }
    $("rubric-q-title").textContent = `${q.name}（満点 ${q.max_score}）`;
    const hasRefs = q.ref_images && q.ref_images.length > 0;
    const hasModelText = Boolean((q.model_answer || "").trim());
    const hasCriteria = Boolean((q.rubric || "").trim());

    if (hasModelText || !hasRefs) {
      $("rubric-model-wrap").classList.remove("hidden");
      $("rubric-model-answer").textContent = q.model_answer || "（未登録）";
    } else {
      $("rubric-model-wrap").classList.add("hidden");
    }

    if (hasCriteria) {
      $("rubric-criteria-wrap").classList.remove("hidden");
      $("rubric-criteria").textContent = q.rubric;
    } else {
      $("rubric-criteria-wrap").classList.add("hidden");
    }

    if (q.prompt) {
      $("rubric-prompt-wrap").classList.remove("hidden");
      $("rubric-prompt").textContent = q.prompt;
    } else {
      $("rubric-prompt-wrap").classList.add("hidden");
    }

    if (q.reference_info) {
      $("rubric-refinfo-wrap").classList.remove("hidden");
      // Strictly plain text: never create clickable/auto-fetched links
      $("rubric-refinfo").textContent = q.reference_info;
    } else {
      $("rubric-refinfo-wrap").classList.add("hidden");
    }

    const refWrap = $("rubric-refimgs-wrap");
    const refList = $("rubric-refimgs");
    clearEl(refList);
    if (q.ref_images && q.ref_images.length > 0) {
      refWrap.classList.remove("hidden");
      for (const ref of q.ref_images) {
        const url = `/api/projects/${encodeURIComponent(state.currentProject.id)}/ref-images/${encodeURIComponent(ref.id)}`;
        const btn = el(
          "button",
          {
            type: "button",
            className: "ref-thumb-btn",
            title: `${ref.original_filename} を拡大表示`,
            onClick: () => {
              openModal({
                title: `参考画像: ${ref.original_filename}`,
                bodyNodes: el("img", {
                  src: url,
                  alt: ref.original_filename,
                  style: "max-width:100%; height:auto; display:block; margin:0 auto;",
                }),
              });
            },
          },
          el("img", { src: url, alt: ref.original_filename, loading: "lazy" })
        );
        refList.appendChild(btn);
      }
    } else {
      refWrap.classList.add("hidden");
    }
  }

  function openExpandedRubricModal() {
    const ans = getCurrentAnswer();
    const q = ans ? getQuestionById(ans.question_id) : null;
    if (!q) return;

    const nodes = [];
    if ((q.model_answer || "").trim()) {
      nodes.push(
        el("div", { className: "rubric-section", style: "margin-bottom:12px;" }, [
          el("div", { className: "rubric-label", text: "模範解答" }),
          el("pre", {
            className: "rubric-text rubric-text-main",
            style: "font-size:17px; line-height:1.7;",
            text: q.model_answer,
          }),
        ])
      );
    }
    if (q.ref_images && q.ref_images.length > 0) {
      for (const ref of q.ref_images) {
        const url = `/api/projects/${encodeURIComponent(state.currentProject.id)}/ref-images/${encodeURIComponent(ref.id)}`;
        nodes.push(
          el("div", { className: "rubric-section", style: "margin-bottom:12px;" }, [
            el("div", { className: "rubric-label", text: `参考画像: ${ref.original_filename}` }),
            el("img", {
              src: url,
              alt: ref.original_filename,
              style: "max-width:100%; height:auto; display:block; margin:0 auto; border:1px solid #d8dee6; border-radius:6px;",
            }),
          ])
        );
      }
    }
    if ((q.rubric || "").trim()) {
      nodes.push(
        el("div", { className: "rubric-section", style: "margin-bottom:12px;" }, [
          el("div", { className: "rubric-label", text: "採点基準・部分点" }),
          el("pre", { className: "rubric-text", style: "font-size:15px;", text: q.rubric }),
        ])
      );
    }
    if ((q.prompt || "").trim()) {
      nodes.push(
        el("div", { className: "rubric-section", style: "margin-bottom:12px;" }, [
          el("div", { className: "rubric-label", text: "問題文" }),
          el("pre", { className: "rubric-text", text: q.prompt }),
        ])
      );
    }
    if (nodes.length === 0) {
      nodes.push(el("p", { className: "muted", text: "この設問の模範解答・参考画像はまだ登録されていません。" }));
    }

    openModal({
      title: `${q.name}（満点 ${q.max_score}）— 模範解答`,
      bodyNodes: nodes,
    });
  }

  function renderPresetChips() {
    const container = $("preset-chips");
    clearEl(container);
    if (state.presetComments.length === 0) {
      container.appendChild(el("span", { className: "muted small", text: "（未登録）" }));
      return;
    }
    for (const c of state.presetComments) {
      container.appendChild(
        el("button", {
          type: "button",
          className: "preset-chip",
          text: c.text,
          onClick: () => insertPresetComment(c.text),
        })
      );
    }
  }

  function insertPresetComment(text) {
    if (!state.currentAnswerId) return;
    const area = $("grade-comment");
    const cur = area.value;
    area.value = cur ? `${cur}\n${text}` : text;
    syncCommentDrawerUI(area.value);
    markFormDirty();
    scheduleAutosave();
    area.focus();
  }

  // ---------------------------------------------------------------------------
  // Image Viewer (Zoom / Pan / Rotate / Fit / 100% / Page Switch — display only)
  // ---------------------------------------------------------------------------
  function applyViewerTransform() {
    const v = state.viewer;
    const wrap = $("viewer-transform");
    wrap.style.transform = `translate(-50%, -50%) translate(${v.tx}px, ${v.ty}px) scale(${v.scale}) rotate(${v.rotation}deg)`;
    $("zoom-label").textContent = `${Math.round(v.scale * 100)}%`;
  }

  function fitViewerToStage() {
    const v = state.viewer;
    if (!v.naturalWidth || !v.naturalHeight) return;
    const stage = $("viewer-stage");
    const sw = Math.max(stage.clientWidth - 24, 100);
    const sh = Math.max(stage.clientHeight - 24, 100);
    const rotated = Math.abs(v.rotation % 180) === 90;
    const iw = rotated ? v.naturalHeight : v.naturalWidth;
    const ih = rotated ? v.naturalWidth : v.naturalHeight;
    const ratio = Math.min(sw / iw, sh / ih);
    v.scale = Math.max(0.1, Math.min(ratio, 4));
    v.tx = 0;
    v.ty = 0;
    applyViewerTransform();
  }

  function actualSizeViewer() {
    const v = state.viewer;
    v.scale = 1.0;
    v.tx = 0;
    v.ty = 0;
    applyViewerTransform();
  }

  function zoomViewer(factor) {
    const v = state.viewer;
    v.scale = Math.max(0.1, Math.min(v.scale * factor, 8.0));
    applyViewerTransform();
  }

  function rotateViewer(deltaDeg) {
    const v = state.viewer;
    v.rotation = (v.rotation + deltaDeg + 360) % 360;
    if (v.loadedImgId) {
      if (v.rotation === 0) {
        delete state.rotationByImageId[v.loadedImgId];
      } else {
        state.rotationByImageId[v.loadedImgId] = v.rotation;
      }
      if (state.currentProject) {
        try {
          sessionStorage.setItem(
            `lg_rotations_${state.currentProject.id}`,
            JSON.stringify(state.rotationByImageId)
          );
        } catch (_e) {
          // Ignore storage quota errors cleanly
        }
      }
    }
    fitViewerToStage();
  }

  function renderViewerForCurrentAnswer() {
    const ans = getCurrentAnswer();
    const imgEl = $("viewer-img");
    const wrap = $("viewer-transform");
    const placeholder = $("viewer-placeholder");

    if (!ans) {
      renderEmptyGradingState();
      return;
    }

    const stuDisplay =
      ans.student_number && !ans.student_label.includes(ans.student_number)
        ? `${ans.student_label}（${ans.student_number}）`
        : ans.student_label;
    $("meta-student").textContent = stuDisplay;
    $("meta-question").textContent = ans.question_name;

    const pages = ans.images || [];
    if (pages.length === 0) {
      $("meta-page").textContent = "ページ 0 / 0";
      $("meta-filename").textContent = "画像なし";
      $("meta-filename").title = "";
      wrap.classList.add("hidden");
      placeholder.classList.remove("hidden");
      placeholder.textContent = "この答案には画像が割り当てられていません。";
      updatePageButtons(0, 0);
      return;
    }

    if (state.currentPageIndex >= pages.length) {
      state.currentPageIndex = pages.length - 1;
    }
    if (state.currentPageIndex < 0) {
      state.currentPageIndex = 0;
    }

    const page = pages[state.currentPageIndex];
    $("meta-page").textContent = `ページ ${state.currentPageIndex + 1} / ${pages.length}`;
    const sourceLabel = page.original_zip
      ? `${page.original_zip} :: ${page.original_relpath}`
      : page.original_filename;
    $("meta-filename").textContent = sourceLabel;
    $("meta-filename").title = sourceLabel;
    updatePageButtons(state.currentPageIndex, pages.length);

    const url = `/api/projects/${encodeURIComponent(state.currentProject.id)}/images/${encodeURIComponent(page.id)}/file`;

    // If switching between questions of the same student that share the exact same image, keep it displayed smoothly
    if (
      state.viewer.loadedImgId === page.id &&
      !wrap.classList.contains("hidden") &&
      imgEl.complete &&
      imgEl.naturalWidth > 0
    ) {
      return;
    }

    // Show loading state while switching to a different image (restore temporary session rotation if any)
    state.viewer.rotation = state.rotationByImageId[page.id] || 0;
    state.viewer.tx = 0;
    state.viewer.ty = 0;
    state.viewer.loadedImgId = page.id;
    wrap.classList.add("hidden");
    placeholder.classList.remove("hidden");
    placeholder.textContent = "画像を読み込み中...";

    imgEl.onload = () => {
      if (state.viewer.loadedImgId !== page.id) return;
      state.viewer.naturalWidth = imgEl.naturalWidth;
      state.viewer.naturalHeight = imgEl.naturalHeight;
      placeholder.classList.add("hidden");
      wrap.classList.remove("hidden");
      fitViewerToStage();
    };
    imgEl.onerror = () => {
      if (state.viewer.loadedImgId !== page.id) return;
      wrap.classList.add("hidden");
      placeholder.classList.remove("hidden");
      placeholder.textContent = "画像の読み込みに失敗しました。";
    };
    imgEl.src = url;
  }

  function updatePageButtons(idx, total) {
    $("btn-prev-page").disabled = total <= 1 || idx <= 0;
    $("btn-next-page").disabled = total <= 1 || idx >= total - 1;
    $("btn-swap-page-prev").disabled = total <= 1 || idx <= 0;
    $("btn-swap-page-next").disabled = total <= 1 || idx >= total - 1;
  }

  async function swapCurrentAnswerPage(delta) {
    const ans = getCurrentAnswer();
    if (!ans || !ans.images || ans.images.length <= 1) return;
    const curIdx = state.currentPageIndex;
    const targetIdx = curIdx + delta;
    if (targetIdx < 0 || targetIdx >= ans.images.length) return;

    const ids = ans.images.map((i) => i.id);
    [ids[curIdx], ids[targetIdx]] = [ids[targetIdx], ids[curIdx]];

    try {
      const res = await apiRequest(
        `/api/projects/${encodeURIComponent(state.currentProject.id)}/answers/${encodeURIComponent(ans.id)}/pages`,
        { method: "PUT", body: { image_ids: ids } }
      );
      const aIdx = state.answers.findIndex((a) => a.id === ans.id);
      if (aIdx >= 0) {
        state.answers[aIdx] = res.answer;
      }
      // Keep any other in-memory answers of the same student sharing the same pages synchronized
      const newOrderIds = res.answer.images.map((i) => i.id);
      const newOrderSet = new Set(newOrderIds);
      for (const other of state.answers) {
        if (other.student_id === ans.student_id && other.id !== ans.id && other.images.length === newOrderIds.length) {
          if (other.images.every((i) => newOrderSet.has(i.id))) {
            const byId = new Map(other.images.map((i) => [i.id, i]));
            other.images = newOrderIds.map((id, idx) => Object.assign({}, byId.get(id), { page_order: idx }));
          }
        }
      }
      state.currentPageIndex = targetIdx;
      rememberStudentPage(ans.student_id, targetIdx, res.answer.images[targetIdx]?.id);
      renderViewerForCurrentAnswer();
      showToast("ページ順を入れ替えました。", "success");
    } catch (err) {
      showToast(err.message, "error");
    }
  }

  function updateNavButtons() {
    const idx = state.answers.findIndex((a) => a.id === state.currentAnswerId);
    const hasAns = idx >= 0;
    $("btn-prev-answer").disabled = !hasAns || idx <= 0;
    $("btn-next-answer").disabled = !hasAns || idx >= state.answers.length - 1;
    if (!hasAns) {
      updateMarkButtonsUI("ungraded", "", true);
    }
  }

  // ---------------------------------------------------------------------------
  // Autosave, Explicit Finalize/Hold & Concurrency Guard
  // ---------------------------------------------------------------------------
  function setSaveIndicator(mode, label) {
    state.saveState = mode;
    const badge = $("save-indicator");
    badge.className = `save-badge save-${mode}`;
    badge.textContent = label;
    $("btn-retry-save").classList.toggle("hidden", mode !== "error");
  }

  function markFormDirty() {
    state.dirty = true;
    setSaveIndicator("dirty", "未保存");
    $("grade-error").classList.add("hidden");
    $("grade-error").textContent = "";
  }

  function scheduleAutosave() {
    clearTimeout(state.saveTimer);
    if (!state.currentAnswerId) return;
    state.saveTimer = setTimeout(() => {
      const ans = getCurrentAnswer();
      if (!ans || !state.dirty) return;
      saveAnswerForm({ targetStatus: ans.status, isAuto: true });
    }, 550);
  }

  function readFormValues() {
    return {
      grade_mark: state.currentGradeMark || "",
      score: $("grade-score").value.trim(),
      comment: $("grade-comment").value,
      hold_reason: "",
    };
  }

  async function saveAnswerForm({
    targetStatus,
    targetGradeMark = undefined,
    targetScore = undefined,
    isAuto = false,
  }) {
    const ans = getCurrentAnswer();
    if (!ans || !state.currentProject) return true;

    clearTimeout(state.saveTimer);
    state.saveTimer = null;

    const answerId = ans.id;
    const formVals = readFormValues();
    const gradeMarkToSave =
      targetGradeMark !== undefined ? targetGradeMark : formVals.grade_mark;
    const scoreToSave = targetScore !== undefined ? targetScore : formVals.score;

    // Local guard: △ requires manual partial score
    if (targetStatus === "graded" && gradeMarkToSave === "triangle" && scoreToSave === "") {
      const msg = "△の場合は部分点（0〜満点）を手動で入力してください。";
      $("grade-error").textContent = msg;
      $("grade-error").classList.remove("hidden");
      setSaveIndicator("error", "部分点を入力");
      $("grade-score").focus();
      return false;
    }

    if (targetStatus === "graded" && !gradeMarkToSave && scoreToSave === "") {
      const msg = "採点済みにするには ◯・△・× を選ぶか、得点を入力してください。";
      $("grade-error").textContent = msg;
      $("grade-error").classList.remove("hidden");
      setSaveIndicator("error", "入力エラー");
      return false;
    }

    const seq = ++state.saveSeqCounter;
    state.latestReqSeqByAnswer[answerId] = seq;
    setSaveIndicator("saving", "保存中...");
    $("grade-error").classList.add("hidden");

    const promise = (async () => {
      try {
        const res = await apiRequest(
          `/api/projects/${encodeURIComponent(state.currentProject.id)}/answers/${encodeURIComponent(answerId)}`,
          {
            method: "PUT",
            body: {
              grade_mark: gradeMarkToSave,
              score: scoreToSave,
              status: targetStatus,
              comment: formVals.comment,
              hold_reason: ans.hold_reason || "",
              client_seq: seq,
            },
          }
        );

        // Concurrency guard: never let an older out-of-order response overwrite newer state
        const prevAck = state.latestAckSeqByAnswer[answerId] || 0;
        if (seq >= prevAck) {
          state.latestAckSeqByAnswer[answerId] = seq;
          const idx = state.answers.findIndex((a) => a.id === answerId);
          if (idx >= 0) {
            const oldStatus = state.answers[idx].status;
            state.answers[idx] = res.answer;
            if (oldStatus !== res.answer.status) {
              state.scopeCounts[oldStatus] = Math.max(0, (state.scopeCounts[oldStatus] || 0) - 1);
              state.scopeCounts[res.answer.status] = (state.scopeCounts[res.answer.status] || 0) + 1;
            }
            updateAnswerRowInList(res.answer);
          }
          if (res.stats && state.currentProject) {
            state.currentProject.stats = res.stats;
          }
          renderGradingProgress();
        }

        // Only update active form indicator if still on the exact same answer & latest seq
        if (
          state.currentAnswerId === answerId &&
          state.latestReqSeqByAnswer[answerId] === seq
        ) {
          state.dirty = false;
          state.pendingTriangleMode = false;
          state.currentGradeMark = res.answer.grade_mark || "";
          $("grade-score").value = res.answer.score;
          const disp = getStatusDisplay(res.answer);
          const badge = $("grade-status-badge");
          badge.className = disp.pillClass;
          badge.textContent = disp.text;
          $("btn-reset-ungraded").classList.toggle("hidden", res.answer.status === "ungraded");
          setTriangleBoxActive(res.answer.status === "graded" && res.answer.grade_mark === "triangle");
          updateMarkButtonsUI(res.answer.status, state.currentGradeMark, false);
          setSaveIndicator("saved", "保存済み");
        }
        return true;
      } catch (err) {
        // Only surface error on UI if still on the same answer
        if (state.currentAnswerId === answerId) {
          state.dirty = true;
          setSaveIndicator("error", "保存失敗");
          $("grade-error").textContent = err.message || "保存に失敗しました。再試行してください。";
          $("grade-error").classList.remove("hidden");
          if (!isAuto) {
            showToast(err.message || "保存に失敗しました。", "error");
          }
        }
        return false;
      } finally {
        if (state.inFlightPromiseByAnswer[answerId] === promise) {
          delete state.inFlightPromiseByAnswer[answerId];
        }
      }
    })();

    state.inFlightPromiseByAnswer[answerId] = promise;
    return promise;
  }

  async function flushPendingSave() {
    clearTimeout(state.saveTimer);
    state.saveTimer = null;

    const answerId = state.currentAnswerId;
    if (!answerId) return true;

    const inFlight = state.inFlightPromiseByAnswer[answerId];
    if (inFlight) {
      const ok = await inFlight;
      if (!ok) return false;
    }

    if (state.dirty || state.saveState === "error") {
      const ans = getCurrentAnswer();
      if (!ans) return true;
      return await saveAnswerForm({ targetStatus: ans.status, isAuto: false });
    }
    return true;
  }

  async function handleSelectAnswerClick(targetAnswerId) {
    if (targetAnswerId === state.currentAnswerId) return;
    const ok = await flushPendingSave();
    if (!ok) {
      showToast("現在の答案を保存できないため移動しませんでした。", "error");
      return;
    }
    selectAnswerLocal(targetAnswerId);
  }

  async function moveRelativeAnswer(delta) {
    const idx = state.answers.findIndex((a) => a.id === state.currentAnswerId);
    if (idx < 0) return;
    const nextIdx = idx + delta;
    if (nextIdx < 0 || nextIdx >= state.answers.length) {
      showToast(delta > 0 ? "最後の答案です。" : "最初の答案です。");
      return;
    }
    const ok = await flushPendingSave();
    if (!ok) {
      showToast("保存に失敗したため次の答案へ移動しませんでした。", "error");
      return;
    }
    selectAnswerLocal(state.answers[nextIdx].id);
  }

  function activateTriangleInput() {
    const ans = getCurrentAnswer();
    if (!ans) return;
    state.currentGradeMark = "triangle";
    state.pendingTriangleMode = true;
    updateMarkButtonsUI("graded", "triangle", false);
    setTriangleBoxActive(true);
    $("grade-error").classList.add("hidden");
    const scoreEl = $("grade-score");
    // If previous score was auto-filled max or 0 from ◯/×, select it for instant overwrite
    scoreEl.focus();
    scoreEl.select();
  }

  async function gradeWithCircle() {
    const ans = getCurrentAnswer();
    if (!ans) return;
    state.pendingTriangleMode = false;
    $("grade-score").value = ans.max_score;
    await finalizeAndAdvance("graded", "circle", { targetScore: ans.max_score });
  }

  async function gradeWithCross() {
    const ans = getCurrentAnswer();
    if (!ans) return;
    state.pendingTriangleMode = false;
    $("grade-score").value = "0";
    await finalizeAndAdvance("graded", "cross", { targetScore: "0" });
  }

  function moveRelativePage(delta) {
    const ans = getCurrentAnswer();
    if (!ans || !ans.images || ans.images.length <= 1) return;
    const nextIdx = state.currentPageIndex + delta;
    if (nextIdx < 0 || nextIdx >= ans.images.length) return;
    state.currentPageIndex = nextIdx;
    rememberStudentPage(ans.student_id, state.currentPageIndex, ans.images[state.currentPageIndex]?.id);
    renderViewerForCurrentAnswer();
  }

  async function confirmManualScore() {
    const mark = state.pendingTriangleMode
      ? "triangle"
      : state.currentGradeMark || "triangle";
    const scoreEl = $("grade-score");
    await finalizeAndAdvance("graded", mark, { focusScore: false });
    // Release input focus after confirming so 1/2/3/0/4/6 and Arrow keys work immediately on the next answer
    if (document.activeElement === scoreEl) {
      scoreEl.blur();
    }
  }

  async function finalizeAndAdvance(
    targetStatus,
    targetGradeMark = undefined,
    { focusScore = false, targetScore = undefined } = {}
  ) {
    const currentIdx = state.answers.findIndex((a) => a.id === state.currentAnswerId);
    if (currentIdx < 0) return;

    const ok = await saveAnswerForm({
      targetStatus,
      targetGradeMark,
      targetScore,
      isAuto: false,
    });
    if (!ok) {
      // Never advance on failure; keep user input in place
      return;
    }

    // If active status filter hides the newly updated status, reload list cleanly
    if (state.filterStatus !== "all" && state.filterStatus !== targetStatus) {
      const nextCandidate =
        state.answers[currentIdx + 1]?.id || state.answers[currentIdx - 1]?.id || null;
      await loadGradingAnswers({ keepCurrentId: nextCandidate });
      if (focusScore && state.currentAnswerId) {
        $("grade-score").focus();
        $("grade-score").select();
      }
      return;
    }

    if (!state.autoAdvance) {
      return;
    }

    if (currentIdx + 1 < state.answers.length) {
      selectAnswerLocal(state.answers[currentIdx + 1].id);
      if (focusScore) {
        $("grade-score").focus();
        $("grade-score").select();
      }
    } else {
      const lbl =
        targetStatus === "hold"
          ? "保留"
          : targetGradeMark && GRADE_MARK_LABELS[targetGradeMark]
          ? GRADE_MARK_LABELS[targetGradeMark]
          : "採点済み";
      showToast(`${lbl} で保存しました（表示中の最後の答案です）。`, "success");
    }
  }

  // ---------------------------------------------------------------------------
  // Import & Mapping View
  // ---------------------------------------------------------------------------
  async function refreshImportView() {
    if (!state.currentProject) return;
    renderStudentList();
    populateAssignDropdowns();
    await loadImagesList();
    await loadAnswerPagesList();
    await loadSubmissionStatus();
  }

  async function loadSubmissionStatus() {
    if (!state.currentProject) return;
    const box = $("submission-status-body");
    if (!box) return;
    try {
      const res = await apiRequest(
        `/api/projects/${encodeURIComponent(state.currentProject.id)}/submission-status`
      );
      state.submissionStatus = res.submission_status;
      if (res.students) {
        const prevSig = state.students.map((s) => `${s.id}:${s.label}`).join("|");
        const nextSig = res.students.map((s) => `${s.id}:${s.label}`).join("|");
        state.students = res.students;
        renderStudentList();
        if (prevSig !== nextSig && state.activeTab === "import") {
          loadImagesList();
          loadAnswerPagesList();
        }
      }
      renderSubmissionStatus(res.submission_status);
      populateAssignDropdowns();
    } catch (err) {
      clearEl(box);
      box.appendChild(el("div", { className: "inline-error", text: err.message }));
    }
  }

  function renderSubmissionStatus(st) {
    const box = $("submission-status-body");
    if (!box) return;
    clearEl(box);

    const subjLabel = st.subject_name || "未分類";
    if (!st.has_roster) {
      box.appendChild(
        el("p", {
          className: "muted small",
          style: "margin:0;",
          text: `「${subjLabel}」の名簿はまだ登録されていません。右上の「名簿を登録・編集」から Excel コピペまたは CSV / XLSX を登録すると、未提出者一覧の確認とまとめ XLSX の名簿順出力が使えます。`,
        })
      );
      return;
    }

    box.appendChild(
      el("div", { className: "submission-summary-row" }, [
        el("span", { className: "badge", text: `科目: ${subjLabel}` }),
        el("span", { className: "badge", text: `名簿 ${st.roster_count}名` }),
        el("span", {
          className: "badge badge-assigned",
          text: `提出済 ${st.submitted_roster_count}名`,
        }),
        el("span", {
          className: st.missing_count > 0 ? "badge badge-unassigned" : "badge badge-assigned",
          text: `未提出 ${st.missing_count}名`,
        }),
      ])
    );

    if (st.missing_count > 0) {
      const list = el("div", { className: "missing-list" });
      for (const m of st.missing) {
        list.appendChild(
          el("div", { className: "missing-row" }, [
            el("code", { text: m.student_number }),
            el("span", { text: m.full_name || "" }),
          ])
        );
      }
      box.appendChild(
        el("div", { className: "missing-box" }, [
          el("div", { className: "missing-box-header" }, [
            el("strong", { text: `未提出者（${st.missing_count}名）` }),
            el("button", {
              type: "button",
              className: "btn btn-xs btn-secondary",
              text: "一覧をコピー",
              onClick: async () => {
                const lines = st.missing
                  .map((m) => (m.full_name ? `${m.student_number}\t${m.full_name}` : m.student_number))
                  .join("\n");
                try {
                  await navigator.clipboard.writeText(lines);
                  showToast("未提出者一覧をクリップボードにコピーしました。", "success");
                } catch (_e) {
                  showToast("クリップボードへのコピーに失敗しました。", "error");
                }
              },
            }),
          ]),
          list,
        ])
      );
    } else {
      box.appendChild(
        el("div", {
          className: "small",
          style: "color: var(--success); font-weight: 600;",
          text: "名簿の全員が提出済みです！",
        })
      );
    }

    if (st.extra_count > 0) {
      const extraList = el("div", { className: "missing-list" });
      for (const ex of st.extra) {
        const txt = ex.student_number ? `${ex.student_number} ${ex.full_name || ""}`.trim() : ex.label;
        extraList.appendChild(
          el("div", { className: "missing-row" }, [el("span", { text: txt })])
        );
      }
      box.appendChild(
        el("div", { className: "warning-box", style: "margin-bottom:0;" }, [
          el("strong", {
            text: `名簿外の提出（${st.extra_count}名・学籍番号の入力ミス等を確認）`,
          }),
          extraList,
        ])
      );
    }
  }

  function renderStudentList() {
    const container = $("student-list");
    clearEl(container);
    if (state.students.length === 0) {
      container.appendChild(
        el("div", { className: "empty-state", text: "学生が未登録です。上のフォームから追加してください。" })
      );
      return;
    }
    state.students.forEach((stu, idx) => {
      const subParts = [];
      if (stu.student_number) subParts.push(`番号: ${stu.student_number}`);
      if (stu.full_name) subParts.push(`氏名: ${stu.full_name}`);
      const row = el("div", { className: "list-row" }, [
        el("div", { className: "list-row-main" }, [
          el("strong", { text: stu.label }),
          subParts.length > 0
            ? el("div", { className: "muted small", text: subParts.join(" / ") })
            : null,
        ]),
        el("div", { className: "list-row-actions" }, [
          el("button", {
            type: "button",
            className: "btn btn-xs btn-secondary",
            text: "↑",
            disabled: idx === 0,
            onClick: () => moveStudent(idx, -1),
          }),
          el("button", {
            type: "button",
            className: "btn btn-xs btn-secondary",
            text: "↓",
            disabled: idx === state.students.length - 1,
            onClick: () => moveStudent(idx, 1),
          }),
          el("button", {
            type: "button",
            className: "btn btn-xs btn-ghost",
            text: "編集",
            onClick: () => openEditStudentModal(stu),
          }),
          el("button", {
            type: "button",
            className: "btn btn-xs btn-ghost",
            text: "削除",
            onClick: () => handleDeleteStudent(stu),
          }),
        ]),
      ]);
      container.appendChild(row);
    });
  }

  async function moveStudent(idx, delta) {
    const arr = [...state.students];
    const target = idx + delta;
    if (target < 0 || target >= arr.length) return;
    [arr[idx], arr[target]] = [arr[target], arr[idx]];
    try {
      const res = await apiRequest(
        `/api/projects/${encodeURIComponent(state.currentProject.id)}/students/reorder`,
        { method: "POST", body: { student_ids: arr.map((s) => s.id) } }
      );
      state.students = res.students;
      renderStudentList();
      populateAssignDropdowns();
    } catch (err) {
      showToast(err.message, "error");
    }
  }

  function openEditStudentModal(stu) {
    const inpLabel = el("input", { type: "text", value: stu.label });
    const inpNum = el("input", { type: "text", value: stu.student_number || "" });
    const inpName = el("input", { type: "text", value: stu.full_name || "" });
    const form = el("div", { className: "stack-form" }, [
      el("label", {}, ["識別ラベル（必須）", inpLabel]),
      el("label", {}, ["学籍番号（任意）", inpNum]),
      el("label", {}, ["氏名（任意）", inpName]),
    ]);
    openModal({
      title: "学生情報の編集",
      bodyNodes: form,
      actions: [
        { label: "キャンセル", className: "btn btn-secondary", onClick: closeModal },
        {
          label: "保存",
          className: "btn btn-primary",
          onClick: async () => {
            try {
              const res = await apiRequest(
                `/api/projects/${encodeURIComponent(state.currentProject.id)}/students/${encodeURIComponent(stu.id)}`,
                {
                  method: "PATCH",
                  body: {
                    label: inpLabel.value,
                    student_number: inpNum.value,
                    full_name: inpName.value,
                  },
                }
              );
              state.students = res.students;
              closeModal();
              renderStudentList();
              populateAssignDropdowns();
              await loadAnswerPagesList();
              await loadSubmissionStatus();
              showToast("学生情報を更新しました。", "success");
            } catch (err) {
              showToast(err.message, "error");
            }
          },
        },
      ],
    });
  }

  async function handleDeleteStudent(stu) {
    try {
      const res = await apiRequest(
        `/api/projects/${encodeURIComponent(state.currentProject.id)}/students/${encodeURIComponent(stu.id)}`,
        { method: "DELETE" }
      );
      state.students = res.students;
      state.currentProject.stats = res.stats;
      renderStudentList();
      populateAssignDropdowns();
      await loadImagesList();
      await loadAnswerPagesList();
      await loadSubmissionStatus();
      showToast("学生を削除しました。", "success");
    } catch (err) {
      if (err.status === 409 && err.data?.requires_confirmation) {
        const ok = await showConfirmModal({
          title: "学生削除の確認",
          bodyNodes: err.message,
          confirmLabel: "削除する",
          confirmClass: "btn btn-danger",
        });
        if (ok) {
          try {
            const res = await apiRequest(
              `/api/projects/${encodeURIComponent(state.currentProject.id)}/students/${encodeURIComponent(stu.id)}?confirm=true`,
              { method: "DELETE" }
            );
            state.students = res.students;
            state.currentProject.stats = res.stats;
            renderStudentList();
            populateAssignDropdowns();
            await loadImagesList();
            await loadAnswerPagesList();
            await loadSubmissionStatus();
            showToast("学生を削除しました。", "success");
          } catch (err2) {
            showToast(err2.message, "error");
          }
        }
      } else {
        showToast(err.message, "error");
      }
    }
  }

  function populateAssignDropdowns() {
    const stuSel = $("assign-student");
    const qSel = $("assign-question");
    const prevStu = stuSel.value;
    const prevQ = qSel.value;

    clearEl(stuSel);
    stuSel.appendChild(el("option", { value: "", text: "学生を選択..." }));

    const missingRoster = state.submissionStatus?.has_roster
      ? state.submissionStatus.missing || []
      : [];
    const existingByNum = new Map();
    for (const s of state.students) {
      const numKey = (s.student_number || "").trim().toLowerCase();
      if (numKey) existingByNum.set(numKey, s);
    }

    const shownExistingIds = new Set();
    if (missingRoster.length > 0) {
      const grpMissing = el("optgroup", {
        label: `未提出（科目名簿・${missingRoster.length}名）`,
      });
      for (const m of missingRoster) {
        const numKey = (m.student_number || "").trim().toLowerCase();
        const existingStu = numKey ? existingByNum.get(numKey) : null;
        if (existingStu) {
          shownExistingIds.add(existingStu.id);
          const txt = existingStu.student_number
            ? `${existingStu.student_number} ${existingStu.full_name || existingStu.label}`
            : existingStu.label;
          grpMissing.appendChild(el("option", { value: existingStu.id, text: txt }));
        } else {
          const txt = m.full_name
            ? `${m.student_number} ${m.full_name}`
            : m.student_number;
          grpMissing.appendChild(
            el("option", {
              value: `roster::${m.student_number}`,
              text: txt,
              dataset: {
                studentNumber: m.student_number,
                fullName: m.full_name || "",
              },
            })
          );
        }
      }
      stuSel.appendChild(grpMissing);
    }

    const remainingStudents = state.students.filter((s) => !shownExistingIds.has(s.id));
    if (remainingStudents.length > 0) {
      const parentNode =
        missingRoster.length > 0
          ? el("optgroup", { label: `提出済み・登録済み学生（${remainingStudents.length}名）` })
          : stuSel;
      for (const s of remainingStudents) {
        const txt = s.student_number ? `${s.label}（${s.student_number}）` : s.label;
        parentNode.appendChild(el("option", { value: s.id, text: txt }));
      }
      if (parentNode !== stuSel) stuSel.appendChild(parentNode);
    }
    if (prevStu && [...stuSel.options].some((o) => o.value === prevStu)) {
      stuSel.value = prevStu;
    }

    clearEl(qSel);
    if (state.questions.length > 0) {
      qSel.appendChild(
        el("option", {
          value: "__ALL__",
          text: `すべての設問（全${state.questions.length}問）`,
        })
      );
    } else {
      qSel.appendChild(el("option", { value: "", text: "設問を選択..." }));
    }
    for (const q of state.questions) {
      qSel.appendChild(el("option", { value: q.id, text: `${q.name}（満点 ${q.max_score}）` }));
    }
    if (prevQ && (prevQ === "__ALL__" || state.questions.some((q) => q.id === prevQ))) {
      qSel.value = prevQ;
    } else if (state.questions.length > 0) {
      qSel.value = "__ALL__";
    }
  }

  async function loadImagesList() {
    if (!state.currentProject) return;
    const grid = $("image-grid");
    clearEl(grid);
    grid.appendChild(el("div", { className: "empty-state", text: "読み込み中..." }));
    try {
      const res = await apiRequest(
        `/api/projects/${encodeURIComponent(state.currentProject.id)}/images?filter=${encodeURIComponent(state.imageFilter)}`
      );
      state.images = res.images || [];
      if (res.stats) state.currentProject.stats = res.stats;
      // Prune selection to visible/existing images
      const visibleIds = new Set(state.images.map((i) => i.id));
      for (const id of [...state.selectedImageIds]) {
        if (!visibleIds.has(id)) state.selectedImageIds.delete(id);
      }
      renderImageGrid();
    } catch (err) {
      clearEl(grid);
      grid.appendChild(el("div", { className: "inline-error", text: err.message }));
    }
  }

  function renderImageGrid() {
    const grid = $("image-grid");
    clearEl(grid);
    $("selected-img-count").textContent = `${state.selectedImageIds.size}枚選択中`;

    if (state.images.length === 0) {
      grid.appendChild(
        el("div", {
          className: "empty-state",
          text:
            state.imageFilter === "unassigned"
              ? "未割当の画像はありません。"
              : "画像がまだ取り込まれていません。",
        })
      );
      return;
    }

    for (const img of state.images) {
      const selected = state.selectedImageIds.has(img.id);
      const thumbUrl = `/api/projects/${encodeURIComponent(state.currentProject.id)}/images/${encodeURIComponent(img.id)}/thumb`;
      const assignLabel = img.assigned
        ? (img.assignments?.length || 0) > 1
          ? `${img.student_label} / ${img.question_name}`
          : `${img.student_label} / ${img.question_name} (P${(img.page_order || 0) + 1})`
        : "";
      const badges = [
        img.assigned
          ? el("span", {
              className: "badge badge-assigned",
              text: assignLabel,
            })
          : el("span", { className: "badge badge-unassigned", text: "未割当" }),
      ];
      if (img.duplicate_group_size > 1) {
        badges.push(
          el("span", {
            className: "badge badge-dup",
            text: `同一内容あり (${img.duplicate_group_size}件)`,
          })
        );
      }

      const originText = img.original_zip
        ? `ZIP: ${img.original_zip} / ${img.original_relpath}`
        : `画像: ${img.original_filename}`;

      const card = el(
        "div",
        {
          className: `image-card${selected ? " selected" : ""}`,
          dataset: { imageId: img.id },
          onClick: () => {
            if (state.selectedImageIds.has(img.id)) {
              state.selectedImageIds.delete(img.id);
            } else {
              state.selectedImageIds.add(img.id);
            }
            card.classList.toggle("selected", state.selectedImageIds.has(img.id));
            $("selected-img-count").textContent = `${state.selectedImageIds.size}枚選択中`;
          },
        },
        [
          el("img", {
            className: "image-card-thumb",
            src: thumbUrl,
            alt: img.original_filename,
            loading: "lazy",
          }),
          el("div", { className: "image-card-name", text: img.original_filename }),
          el("div", { className: "image-card-meta", text: originText }),
          el("div", {
            className: "image-card-meta",
            text: `${img.width}×${img.height} / ${formatBytes(img.size_bytes)}`,
          }),
          el("div", { className: "image-card-badges" }, badges),
        ]
      );
      grid.appendChild(card);
    }
  }

  function renderImportReport(report) {
    const box = $("import-report");
    clearEl(box);
    box.classList.remove("hidden");

    box.appendChild(
      el("div", {}, [
        el("strong", {
          text: `取り込み結果: 成功 ${report.imported_count}件 / 重複検出 ${report.duplicate_count}件 / スキップ ${report.skipped_count}件 / エラー ${report.error_count}件`,
        }),
      ])
    );

    if (report.duplicates && report.duplicates.length > 0) {
      const ul = el("ul", { className: "report-list" });
      for (const d of report.duplicates) {
        const src = d.imported_image.original_zip
          ? `${d.imported_image.original_zip} :: ${d.imported_image.original_relpath}`
          : d.imported_image.original_filename;
        const matchedNames = d.existing_matches
          .map((m) => (m.original_zip ? `${m.original_zip}::${m.original_relpath}` : m.original_filename))
          .join(", ");
        ul.appendChild(
          el("li", {
            text: `${src} — 内容重複（一致先: ${matchedNames}）。同一学生と自動判断せず別画像として保持しました。`,
          })
        );
      }
      box.appendChild(el("div", {}, [el("strong", { text: "内容重複の通知:" }), ul]));
    }

    if (report.errors && report.errors.length > 0) {
      const ul = el("ul", { className: "report-list" });
      for (const e of report.errors) {
        ul.appendChild(el("li", { text: `${e.source} — ${e.reason}` }));
      }
      box.appendChild(
        el("div", { className: "inline-error" }, [el("strong", { text: "取り込めなかったファイル:" }), ul])
      );
    }

    if (report.skipped && report.skipped.length > 0) {
      const ul = el("ul", { className: "report-list" });
      for (const s of report.skipped) {
        ul.appendChild(el("li", { text: `${s.source} — ${s.reason}` }));
      }
      box.appendChild(el("div", {}, [el("strong", { text: "スキップしたファイル:" }), ul]));
    }
  }

  async function assignSelectedImages(confirmReassign = false) {
    const stuSel = $("assign-student");
    const studentVal = stuSel.value;
    const questionId = $("assign-question").value;
    const imageIds = [...state.selectedImageIds];

    if (!studentVal || !questionId) {
      showToast("割り当て先の学生と設問を選択してください。", "error");
      return;
    }
    if (imageIds.length === 0) {
      showToast("画像を1枚以上選択してください。", "error");
      return;
    }

    const bodyPayload = {
      question_id: questionId,
      image_ids: imageIds,
      confirm_reassign: confirmReassign,
    };
    if (studentVal.startsWith("roster::")) {
      const selectedOpt = stuSel.selectedOptions?.[0];
      bodyPayload.roster_student = {
        student_number: selectedOpt?.dataset?.studentNumber || studentVal.slice("roster::".length),
        full_name: selectedOpt?.dataset?.fullName || "",
      };
    } else {
      bodyPayload.student_id = studentVal;
    }

    try {
      const res = await apiRequest(
        `/api/projects/${encodeURIComponent(state.currentProject.id)}/assignments`,
        {
          method: "POST",
          body: bodyPayload,
        }
      );
      state.currentProject.stats = res.stats;
      if (res.students) {
        state.students = res.students;
        renderStudentList();
      }
      state.selectedImageIds.clear();
      await loadImagesList();
      await loadAnswerPagesList();
      await loadSubmissionStatus();
      showToast(`${imageIds.length}枚の画像を割り当てました。`, "success");
    } catch (err) {
      if (err.status === 409 && err.data?.requires_confirmation) {
        const ul = el("ul", { className: "report-list" });
        for (const imp of err.data.impacts || []) {
          ul.appendChild(
            el("li", {
              text: `${imp.original_filename}（現在: ${imp.student_label} / ${imp.question_name} / 状態: ${STATUS_LABELS[imp.status] || imp.status} / 得点: ${imp.score || "未入力"}）`,
            })
          );
        }
        const ok = await showConfirmModal({
          title: "採点済み答案からの付け替え確認",
          bodyNodes: [
            el("p", { text: err.message }),
            ul,
          ],
          confirmLabel: "理解して付け替える",
          confirmClass: "btn btn-warn",
        });
        if (ok) {
          await assignSelectedImages(true);
        }
      } else {
        showToast(err.message, "error");
      }
    }
  }

  async function unassignSelectedImages(confirmReassign = false) {
    const imageIds = [...state.selectedImageIds];
    if (imageIds.length === 0) {
      showToast("割り当てを解除する画像を選択してください。", "error");
      return;
    }
    try {
      const res = await apiRequest(
        `/api/projects/${encodeURIComponent(state.currentProject.id)}/assignments/unassign`,
        {
          method: "POST",
          body: { image_ids: imageIds, confirm_reassign: confirmReassign },
        }
      );
      state.currentProject.stats = res.stats;
      state.selectedImageIds.clear();
      await loadImagesList();
      await loadAnswerPagesList();
      await loadSubmissionStatus();
      showToast("割り当てを解除しました。", "success");
    } catch (err) {
      if (err.status === 409 && err.data?.requires_confirmation) {
        const ok = await showConfirmModal({
          title: "割り当て解除の確認",
          bodyNodes: err.message,
          confirmLabel: "解除する",
          confirmClass: "btn btn-warn",
        });
        if (ok) {
          await unassignSelectedImages(true);
        }
      } else {
        showToast(err.message, "error");
      }
    }
  }

  async function deleteImagesByIds(imageIds, { skipInitialConfirm = false, confirmGraded = false, labelText = null } = {}) {
    if (!imageIds || imageIds.length === 0) {
      showToast("削除する画像を1枚以上選択してください。", "error");
      return;
    }

    if (!skipInitialConfirm) {
      const targetDesc = labelText
        ? `「${labelText}」をこのプロジェクトから削除します。よろしいですか？`
        : `選択中の ${imageIds.length}枚 の画像をこのプロジェクトから削除します。よろしいですか？`;
      const ok = await showConfirmModal({
        title: "画像の削除確認",
        bodyNodes: [
          el("p", { text: targetDesc }),
          el("p", {
            className: "muted small",
            text: "※ このアプリが取り込んだコピーのみを削除します。元のZIPやPC上の元ファイルは削除されません。",
          }),
        ],
        confirmLabel: "削除する",
        confirmClass: "btn btn-danger",
      });
      if (!ok) return;
    }

    try {
      const res = await apiRequest(
        `/api/projects/${encodeURIComponent(state.currentProject.id)}/images/delete`,
        {
          method: "POST",
          body: { image_ids: imageIds, confirm: confirmGraded },
        }
      );
      state.currentProject.stats = res.stats;
      for (const id of imageIds) state.selectedImageIds.delete(id);
      await loadImagesList();
      await loadAnswerPagesList();
      await loadSubmissionStatus();
      showToast(`${res.deleted_count}枚の画像を削除しました。`, "success");
    } catch (err) {
      if (err.status === 409 && err.data?.requires_confirmation) {
        const ul = el("ul", { className: "report-list" });
        for (const imp of err.data.impacts || []) {
          ul.appendChild(
            el("li", {
              text: `${imp.original_filename}（${imp.student_label} / ${imp.question_name} / 状態: ${STATUS_LABELS[imp.status] || imp.status}）`,
            })
          );
        }
        const ok2 = await showConfirmModal({
          title: "採点済み答案の画像を削除しますか？",
          bodyNodes: [el("p", { text: err.message }), ul],
          confirmLabel: "理解して削除する",
          confirmClass: "btn btn-danger",
        });
        if (ok2) {
          await deleteImagesByIds(imageIds, { skipInitialConfirm: true, confirmGraded: true, labelText });
        }
      } else {
        showToast(err.message, "error");
      }
    }
  }

  async function deleteSelectedImages(skipInitialConfirm = false, confirmGraded = false) {
    return deleteImagesByIds([...state.selectedImageIds], { skipInitialConfirm, confirmGraded });
  }

  async function openAutoAssignModal() {
    if (!state.currentProject) return;
    try {
      const res = await apiRequest(
        `/api/projects/${encodeURIComponent(state.currentProject.id)}/assignments/auto-preview`
      );
      const pv = res.preview;
      if (pv.total_unassigned === 0) {
        showToast("未割当の画像がありません。");
        return;
      }
      if (pv.group_count === 0) {
        openModal({
          title: "フォルダ名・ファイル名から自動対応付け",
          bodyNodes: [
            el("p", {
              text: `未割当画像が ${pv.total_unassigned}枚 ありますが、フォルダ構造（例: 01/学籍番号_名前/...）やファイル名（例: 学籍番号_名前.pdf）から学生を自動識別できませんでした。手動で割り当ててください。`,
            }),
          ],
        });
        return;
      }

      const qSelect = el("select", { style: "width:100%;" });
      if (state.questions.length === 0) {
        qSelect.appendChild(
          el("option", { value: "__auto__", text: "「問1（満点20）」を自動作成して割り当て" })
        );
      } else {
        qSelect.appendChild(
          el("option", {
            value: "__ALL__",
            text: `すべての設問（全${state.questions.length}問）へ一括割り当て`,
          })
        );
        for (const q of state.questions) {
          qSelect.appendChild(
            el("option", { value: q.id, text: `${q.name}（満点 ${q.max_score}）のみ` })
          );
        }
        qSelect.value = "__ALL__";
      }

      const tbody = el("tbody");
      for (const g of pv.groups) {
        tbody.appendChild(
          el("tr", {}, [
            el("td", { text: g.label }),
            el("td", { text: g.student_number || "-" }),
            el("td", { text: g.full_name || "-" }),
            el("td", { text: `${g.image_count}枚` }),
            el("td", { text: g.existing_student_id ? "既存学生" : "新規作成" }),
            el("td", { className: "muted", text: g.sample_files.join(", ") }),
          ])
        );
      }

      const table = el("table", { className: "preview-table" }, [
        el("thead", {}, [
          el("tr", {}, [
            el("th", { text: "学生ラベル" }),
            el("th", { text: "学籍番号" }),
            el("th", { text: "氏名" }),
            el("th", { text: "枚数" }),
            el("th", { text: "区分" }),
            el("th", { text: "ファイル例" }),
          ]),
        ]),
        tbody,
      ]);

      const bodyNodes = [
        el("p", {
          text: `未割当画像 ${pv.total_unassigned}枚 のうち、${pv.group_count}名分（${pv.matched_images}枚）をフォルダ名・ファイル名から検出しました。ページ順は初期値としてファイル名の自然順で並びます（採点画面上で1クリック入れ替え可能）。`,
        }),
        pv.skipped_zip_duplicates > 0
          ? el("p", {
              className: "muted small",
              text: `※ 同一学生フォルダ内に元画像と同じ内容のZIP重複コピーが ${pv.skipped_zip_duplicates}枚 あったため、重複分の自動割当をスキップしました。`,
            })
          : null,
        pv.unmatched_count > 0
          ? el("p", {
              className: "muted small",
              text: `※ 識別できなかった ${pv.unmatched_count}枚 は未割当のまま残ります。`,
            })
          : null,
        el("div", { className: "stack-form", style: "margin-bottom:10px;" }, [
          el("label", {}, ["割り当て先の設問", qSelect]),
        ]),
        table,
      ];

      openModal({
        title: "フォルダ名・ファイル名から自動対応付け（プレビュー）",
        bodyNodes,
        actions: [
          { label: "キャンセル", className: "btn btn-secondary", onClick: closeModal },
          {
            label: `この内容で一括割り当て（${pv.group_count}名 / ${pv.matched_images}枚）`,
            className: "btn btn-primary",
            onClick: async () => {
              const selectedVal = qSelect.value;
              const payload =
                selectedVal === "__auto__"
                  ? { create_default_question: true }
                  : selectedVal === "__ALL__"
                  ? { all_questions: true }
                  : { question_id: selectedVal };
              try {
                const applyRes = await apiRequest(
                  `/api/projects/${encodeURIComponent(state.currentProject.id)}/assignments/auto-apply`,
                  { method: "POST", body: payload }
                );
                state.students = applyRes.students;
                state.questions = applyRes.questions;
                state.currentProject.stats = applyRes.stats;
                populateGradingQuestionFilter();
                closeModal();
                await refreshImportView();
                const r = applyRes.result;
                showToast(
                  `一括割り当て完了: 学生新規 ${r.created_students}名 / 割当 ${r.assigned_images}枚`,
                  "success"
                );
              } catch (err2) {
                showToast(err2.message, "error");
              }
            },
          },
        ],
      });
    } catch (err) {
      showToast(err.message, "error");
    }
  }

  function populatePagesFilterDropdowns() {
    const stuSel = $("pages-filter-student");
    const qSel = $("pages-filter-question");
    if (!stuSel || !qSel) return;

    clearEl(stuSel);
    stuSel.appendChild(el("option", { value: "", text: "すべての学生" }));
    for (const s of state.students) {
      const txt =
        s.student_number && !s.label.includes(s.student_number)
          ? `${s.label}（${s.student_number}）`
          : s.label;
      stuSel.appendChild(el("option", { value: s.id, text: txt }));
    }
    if (state.pagesFilterStudentId && state.students.some((s) => s.id === state.pagesFilterStudentId)) {
      stuSel.value = state.pagesFilterStudentId;
    } else {
      state.pagesFilterStudentId = "";
      stuSel.value = "";
    }

    clearEl(qSel);
    qSel.appendChild(el("option", { value: "", text: "すべての設問" }));
    for (const q of state.questions) {
      qSel.appendChild(el("option", { value: q.id, text: q.name }));
    }
    if (state.pagesFilterQuestionId && state.questions.some((q) => q.id === state.pagesFilterQuestionId)) {
      qSel.value = state.pagesFilterQuestionId;
    } else {
      state.pagesFilterQuestionId = "";
      qSel.value = "";
    }
  }

  async function loadAnswerPagesList() {
    if (!state.currentProject) return;
    const container = $("answer-pages-list");
    clearEl(container);
    try {
      const res = await apiRequest(
        `/api/projects/${encodeURIComponent(state.currentProject.id)}/answers?sort_mode=by_student`
      );
      state.answerPagesAnswers = res.answers || [];
      populatePagesFilterDropdowns();
      renderAnswerPagesList();
    } catch (err) {
      container.appendChild(el("div", { className: "inline-error", text: err.message }));
    }
  }

  function renderAnswerPagesList() {
    const container = $("answer-pages-list");
    const countEl = $("answer-pages-count");
    const clearBtn = $("btn-pages-filter-clear");
    if (!container) return;
    clearEl(container);

    const allAnswers = state.answerPagesAnswers || [];
    const stuId = state.pagesFilterStudentId;
    const qId = state.pagesFilterQuestionId;
    const qText = (state.pagesFilterQuery || "").trim().toLowerCase();
    const hasFilter = Boolean(stuId || qId || qText);
    if (clearBtn) clearBtn.classList.toggle("hidden", !hasFilter);

    if (allAnswers.length === 0) {
      if (countEl) countEl.textContent = "0件";
      container.appendChild(
        el("div", { className: "empty-state", text: "割り当て済みの答案はまだありません。" })
      );
      return;
    }

    const filtered = allAnswers.filter((ans) => {
      if (stuId && ans.student_id !== stuId) return false;
      if (qId && ans.question_id !== qId) return false;
      if (qText) {
        const hay = `${ans.student_label || ""} ${ans.student_number || ""} ${ans.full_name || ""} ${ans.question_name || ""}`.toLowerCase();
        if (!hay.includes(qText)) return false;
      }
      return true;
    });

    if (countEl) {
      countEl.textContent = hasFilter
        ? `表示中 ${filtered.length}件 / 全 ${allAnswers.length}件`
        : `全 ${allAnswers.length}件`;
    }

    if (filtered.length === 0) {
      container.appendChild(
        el("div", { className: "empty-state", text: "絞り込み条件に一致する答案がありません。" })
      );
      return;
    }

    for (const ans of filtered) {
      const itemsWrap = el("div", { className: "answer-page-items" });
      if (ans.images.length === 0) {
        itemsWrap.appendChild(
          el("div", { className: "muted small", text: "（現在画像が割り当てられていません）" })
        );
      } else {
        ans.images.forEach((img, idx) => {
          const thumbUrl = `/api/projects/${encodeURIComponent(state.currentProject.id)}/images/${encodeURIComponent(img.id)}/thumb`;
          const origin = img.original_zip
            ? `${img.original_zip} :: ${img.original_relpath}`
            : img.original_filename;
          itemsWrap.appendChild(
            el("div", { className: "page-item-row" }, [
              el("strong", { text: `P${idx + 1}` }),
              el("img", { src: thumbUrl, alt: img.original_filename, loading: "lazy" }),
              el("div", { className: "list-row-main" }, [
                el("div", { text: img.original_filename }),
                el("div", { className: "muted small", text: origin }),
              ]),
              el("div", { className: "list-row-actions" }, [
                el("button", {
                  type: "button",
                  className: "btn btn-xs btn-secondary",
                  text: "↑",
                  disabled: idx === 0,
                  onClick: () => moveAnswerPage(ans, idx, -1),
                }),
                el("button", {
                  type: "button",
                  className: "btn btn-xs btn-secondary",
                  text: "↓",
                  disabled: idx === ans.images.length - 1,
                  onClick: () => moveAnswerPage(ans, idx, 1),
                }),
                el("button", {
                  type: "button",
                  className: "btn btn-xs btn-danger",
                  text: "削除",
                  title: "この画像をプロジェクトから削除",
                  onClick: () => deleteImagesByIds([img.id], { labelText: img.original_filename }),
                }),
              ]),
            ])
          );
        });
      }

      const disp = getStatusDisplay(ans);
      const scorePart = ans.score !== "" ? ` / ${ans.score} / ${ans.max_score}` : "";
      const group = el("div", { className: "answer-page-group" }, [
        el("div", { className: "card-header-row" }, [
          el("strong", { text: `${ans.student_label} — ${ans.question_name}` }),
          el("span", {
            className: disp.pillClass,
            text: `${disp.text}${scorePart}`,
          }),
        ]),
        itemsWrap,
      ]);
      container.appendChild(group);
    }
  }

  async function moveAnswerPage(ans, idx, delta) {
    const ids = ans.images.map((i) => i.id);
    const target = idx + delta;
    if (target < 0 || target >= ids.length) return;
    [ids[idx], ids[target]] = [ids[target], ids[idx]];
    try {
      await apiRequest(
        `/api/projects/${encodeURIComponent(state.currentProject.id)}/answers/${encodeURIComponent(ans.id)}/pages`,
        { method: "PUT", body: { image_ids: ids } }
      );
      await loadAnswerPagesList();
      await loadImagesList();
      showToast("ページ順を更新しました。", "success");
    } catch (err) {
      showToast(err.message, "error");
    }
  }

  // ---------------------------------------------------------------------------
  // Questions & Rubrics + Preset Comments View
  // ---------------------------------------------------------------------------
  function renderQuestionsView() {
    renderPointsPolicyBox();
    renderQuestionList();
    renderPresetManageList();
    if (state.editingQuestionId) {
      const q = getQuestionById(state.editingQuestionId);
      if (q) {
        loadQuestionIntoForm(q);
        return;
      }
    }
    resetQuestionForm();
  }

  function renderPointsPolicyBox() {
    const p = state.currentProject;
    if (!p) return;
    $("proj-total-max").value = p.total_max_score || "20";
    $("proj-auto-equal").checked = !!p.auto_equal_points;
    const n = state.questions.length;
    const summaryEl = $("points-policy-summary");
    if (p.auto_equal_points) {
      if (n > 0) {
        summaryEl.textContent = `現在 ${n}問 → 1問あたり ${state.questions[0].max_score}点（回合計 ${p.total_max_score}点）`;
      } else {
        summaryEl.textContent = `合計 ${p.total_max_score}点（設問を追加すると自動で均等配分されます）`;
      }
    } else {
      const manualSum = state.questions.reduce((acc, q) => acc + (q.max_score_x100 || 0), 0);
      const sumStr = (manualSum / 100).toString();
      summaryEl.textContent = `手動配点モード（現在の設問合計: ${sumStr}点）`;
    }
  }

  function syncQuestionMaxScoreInputMode(currentVal = "") {
    const auto = !!state.currentProject?.auto_equal_points;
    const inp = $("q-max-score");
    const cap = $("q-max-score-caption");
    if (auto) {
      inp.disabled = true;
      inp.required = false;
      inp.value = currentVal || "";
      inp.placeholder = "自動計算（合計 ÷ 問題数）";
      cap.textContent = "満点（自動均等配分ONのため自動計算）";
    } else {
      inp.disabled = false;
      inp.required = true;
      inp.placeholder = "例: 10";
      cap.textContent = "満点（必須・0より大きい値、小数第2位まで）";
    }
  }

  function renderQuestionList() {
    const container = $("question-list");
    clearEl(container);
    if (state.questions.length === 0) {
      container.appendChild(
        el("div", { className: "empty-state", text: "設問がまだありません。右のフォームで作成してください。" })
      );
      return;
    }

    state.questions.forEach((q, idx) => {
      const row = el(
        "div",
        {
          className: `list-row${state.editingQuestionId === q.id ? " active" : ""}`,
        },
        [
          el(
            "div",
            {
              className: "list-row-main",
              style: "cursor:pointer;",
              onClick: () => {
                state.editingQuestionId = q.id;
                renderQuestionList();
                loadQuestionIntoForm(q);
              },
            },
            [
              el("strong", { text: q.name }),
              el("div", {
                className: "muted small",
                text: `満点 ${q.max_score} / 参考画像 ${q.ref_images?.length || 0}枚`,
              }),
            ]
          ),
          el("div", { className: "list-row-actions" }, [
            el("button", {
              type: "button",
              className: "btn btn-xs btn-secondary",
              text: "↑",
              disabled: idx === 0,
              onClick: () => moveQuestion(idx, -1),
            }),
            el("button", {
              type: "button",
              className: "btn btn-xs btn-secondary",
              text: "↓",
              disabled: idx === state.questions.length - 1,
              onClick: () => moveQuestion(idx, 1),
            }),
            el("button", {
              type: "button",
              className: "btn btn-xs btn-ghost",
              text: "削除",
              onClick: () => handleDeleteQuestion(q),
            }),
          ]),
        ]
      );
      container.appendChild(row);
    });
  }

  async function handleDeleteQuestion(q) {
    try {
      const res = await apiRequest(
        `/api/projects/${encodeURIComponent(state.currentProject.id)}/questions/${encodeURIComponent(q.id)}`,
        { method: "DELETE" }
      );
      state.questions = res.questions;
      state.currentProject.stats = res.stats;
      if (state.editingQuestionId === q.id) state.editingQuestionId = null;
      populateGradingQuestionFilter();
      renderQuestionsView();
      showToast(`設問「${q.name}」を削除しました。`, "success");
    } catch (err) {
      if (err.status === 409 && err.data?.requires_confirmation) {
        const ok = await showConfirmModal({
          title: "設問削除の確認",
          bodyNodes: err.message,
          confirmLabel: "削除する",
          confirmClass: "btn btn-danger",
        });
        if (ok) {
          try {
            const res = await apiRequest(
              `/api/projects/${encodeURIComponent(state.currentProject.id)}/questions/${encodeURIComponent(q.id)}?confirm=true`,
              { method: "DELETE" }
            );
            state.questions = res.questions;
            state.currentProject.stats = res.stats;
            if (state.editingQuestionId === q.id) state.editingQuestionId = null;
            populateGradingQuestionFilter();
            renderQuestionsView();
            showToast(`設問「${q.name}」を削除しました。`, "success");
          } catch (err2) {
            showToast(err2.message, "error");
          }
        }
      } else {
        showToast(err.message, "error");
      }
    }
  }

  async function moveQuestion(idx, delta) {
    const arr = [...state.questions];
    const target = idx + delta;
    if (target < 0 || target >= arr.length) return;
    [arr[idx], arr[target]] = [arr[target], arr[idx]];
    try {
      const res = await apiRequest(
        `/api/projects/${encodeURIComponent(state.currentProject.id)}/questions/reorder`,
        { method: "POST", body: { question_ids: arr.map((q) => q.id) } }
      );
      state.questions = res.questions;
      populateGradingQuestionFilter();
      renderQuestionList();
    } catch (err) {
      showToast(err.message, "error");
    }
  }

  function resetQuestionForm() {
    state.editingQuestionId = null;
    $("q-editor-heading").textContent = "新規設問の作成";
    $("q-id").value = "";
    $("q-name").value = "";
    $("q-max-score").value = "";
    $("q-prompt").value = "";
    $("q-model-answer").value = "";
    $("q-rubric").value = "";
    $("q-ref-info").value = "";
    $("q-form-error").classList.add("hidden");
    $("q-ref-images-section").classList.add("hidden");
    syncQuestionMaxScoreInputMode("");
    renderQuestionList();
  }

  function loadQuestionIntoForm(q) {
    state.editingQuestionId = q.id;
    $("q-editor-heading").textContent = `設問の編集: ${q.name}`;
    $("q-id").value = q.id;
    $("q-name").value = q.name;
    $("q-max-score").value = q.max_score;
    $("q-prompt").value = q.prompt || "";
    $("q-model-answer").value = q.model_answer || "";
    $("q-rubric").value = q.rubric || "";
    $("q-ref-info").value = q.reference_info || "";
    $("q-form-error").classList.add("hidden");
    $("q-ref-images-section").classList.remove("hidden");
    syncQuestionMaxScoreInputMode(q.max_score);
    renderQuestionRefImagesManage(q);
  }

  function renderQuestionRefImagesManage(q) {
    const container = $("q-ref-image-list");
    clearEl(container);
    if (!q.ref_images || q.ref_images.length === 0) {
      container.appendChild(el("div", { className: "muted small", text: "参考画像はまだありません。" }));
      return;
    }
    for (const ref of q.ref_images) {
      const url = `/api/projects/${encodeURIComponent(state.currentProject.id)}/ref-images/${encodeURIComponent(ref.id)}`;
      container.appendChild(
        el("div", { className: "ref-manage-item" }, [
          el("img", { src: url, alt: ref.original_filename }),
          el("div", { className: "small", text: ref.original_filename }),
          el("button", {
            type: "button",
            className: "btn btn-xs btn-danger",
            text: "削除",
            onClick: async () => {
              try {
                const res = await apiRequest(
                  `/api/projects/${encodeURIComponent(state.currentProject.id)}/questions/${encodeURIComponent(q.id)}/ref-images/${encodeURIComponent(ref.id)}`,
                  { method: "DELETE" }
                );
                state.questions = res.questions;
                const updated = getQuestionById(q.id);
                if (updated) loadQuestionIntoForm(updated);
                renderQuestionList();
                showToast("参考画像を削除しました。", "success");
              } catch (err) {
                showToast(err.message, "error");
              }
            },
          }),
        ])
      );
    }
  }

  function renderPresetManageList() {
    const container = $("preset-manage-list");
    clearEl(container);
    if (state.presetComments.length === 0) {
      container.appendChild(el("div", { className: "muted small", text: "定型コメントがありません。" }));
      return;
    }
    for (const c of state.presetComments) {
      container.appendChild(
        el("div", { className: "list-row" }, [
          el("div", { className: "list-row-main small", text: c.text }),
          el("div", { className: "list-row-actions" }, [
            el("button", {
              type: "button",
              className: "btn btn-xs btn-ghost",
              text: "編集",
              onClick: () => openEditPresetModal(c),
            }),
            el("button", {
              type: "button",
              className: "btn btn-xs btn-ghost",
              text: "削除",
              onClick: async () => {
                try {
                  const res = await apiRequest(
                    `/api/projects/${encodeURIComponent(state.currentProject.id)}/preset-comments/${encodeURIComponent(c.id)}`,
                    { method: "DELETE" }
                  );
                  state.presetComments = res.preset_comments;
                  renderPresetManageList();
                  renderPresetChips();
                } catch (err) {
                  showToast(err.message, "error");
                }
              },
            }),
          ]),
        ])
      );
    }
  }

  function openEditPresetModal(c) {
    const inp = el("input", { type: "text", value: c.text, style: "width:100%;" });
    openModal({
      title: "定型コメントの編集",
      bodyNodes: el("div", { className: "stack-form" }, [el("label", {}, ["コメント内容", inp])]),
      actions: [
        { label: "キャンセル", className: "btn btn-secondary", onClick: closeModal },
        {
          label: "保存",
          className: "btn btn-primary",
          onClick: async () => {
            try {
              const res = await apiRequest(
                `/api/projects/${encodeURIComponent(state.currentProject.id)}/preset-comments/${encodeURIComponent(c.id)}`,
                { method: "PATCH", body: { text: inp.value } }
              );
              state.presetComments = res.preset_comments;
              closeModal();
              renderPresetManageList();
              renderPresetChips();
              showToast("定型コメントを更新しました。", "success");
            } catch (err) {
              showToast(err.message, "error");
            }
          },
        },
      ],
    });
  }

  // ---------------------------------------------------------------------------
  // Export & Backup View
  // ---------------------------------------------------------------------------
  async function refreshExportView() {
    if (!state.currentProject) return;
    $("export-result").classList.add("hidden");
    $("backup-result").classList.add("hidden");

    try {
      const [sumRes, bkpRes] = await Promise.all([
        apiRequest(`/api/projects/${encodeURIComponent(state.currentProject.id)}/export/summary`),
        apiRequest(`/api/projects/${encodeURIComponent(state.currentProject.id)}/backups`),
      ]);
      renderExportSummary(sumRes.summary);
      renderBackupList(bkpRes.backups || []);
    } catch (err) {
      showToast(err.message, "error");
    }
  }

  function renderExportSummary(sum) {
    const box = $("export-summary-box");
    clearEl(box);
    const tiles = [
      ["全答案", sum.total_answers],
      ["採点済み", sum.graded],
      ["未採点", sum.ungraded],
      ["保留", sum.hold],
      ["未割当画像", sum.unassigned_images],
    ];
    for (const [lbl, val] of tiles) {
      box.appendChild(
        el("div", { className: "summary-tile" }, [
          el("div", { className: "summary-tile-val", text: val }),
          el("div", { className: "summary-tile-lbl", text: lbl }),
        ])
      );
    }

    const warnings = [];
    if (sum.ungraded > 0) warnings.push(`未採点の答案が ${sum.ungraded}件 あります（得点未入力は空欄で出力されます）。`);
    if (sum.hold > 0) warnings.push(`保留の答案が ${sum.hold}件 あります（状態「保留」として出力されます）。`);
    if (sum.unassigned_images > 0) {
      warnings.push(
        `未割当の画像が ${sum.unassigned_images}枚 あります（未割当画像は学生の答案行に含めません）。`
      );
    }

    const warnBox = $("export-warnings");
    clearEl(warnBox);
    if (warnings.length > 0) {
      warnBox.classList.remove("hidden");
      const ul = el("ul", { className: "report-list" });
      for (const w of warnings) ul.appendChild(el("li", { text: w }));
      warnBox.appendChild(el("strong", { text: "出力前の確認事項:" }));
      warnBox.appendChild(ul);
    } else {
      warnBox.classList.add("hidden");
    }
  }

  async function doExport(format) {
    const ok = await flushPendingSave();
    if (!ok) {
      showToast("未保存変更の保存に失敗したため出力を中止しました。", "error");
      return;
    }
    try {
      const res = await apiRequest(
        `/api/projects/${encodeURIComponent(state.currentProject.id)}/export`,
        { method: "POST", body: { format } }
      );
      const exp = res.export;
      const box = $("export-result");
      clearEl(box);
      box.classList.remove("hidden");
      box.appendChild(
        el("div", {}, [
          el("strong", { text: `${format.toUpperCase()} を作成しました（${exp.row_count}行 / ${formatBytes(exp.size_bytes)}）` }),
          el("div", { className: "small", text: `保存先: ${exp.path}` }),
          el("div", { style: "margin-top:6px;" }, [
            el("a", {
              className: "btn btn-sm btn-primary",
              href: exp.download_url,
              download: exp.filename,
              text: `${exp.filename} をダウンロード`,
            }),
          ]),
        ])
      );
      showToast(`${format.toUpperCase()} を出力しました。`, "success");
    } catch (err) {
      showToast(err.message, "error");
    }
  }

  function renderBackupList(backups) {
    const list = $("backup-list");
    clearEl(list);
    if (backups.length === 0) {
      list.appendChild(el("div", { className: "empty-state", text: "バックアップはまだ作成されていません。" }));
      return;
    }
    for (const b of backups) {
      list.appendChild(
        el("div", { className: "list-row" }, [
          el("div", { className: "list-row-main" }, [
            el("div", { text: b.filename }),
            el("div", { className: "muted small", text: `${formatBytes(b.size_bytes)} / ${b.modified_at}` }),
          ]),
          el("a", {
            className: "btn btn-xs btn-secondary",
            href: b.download_url,
            download: b.filename,
            text: "ダウンロード",
          }),
        ])
      );
    }
  }

  async function doCreateBackup() {
    const ok = await flushPendingSave();
    if (!ok) {
      showToast("未保存変更の保存に失敗したためバックアップを中止しました。", "error");
      return;
    }
    try {
      const res = await apiRequest(
        `/api/projects/${encodeURIComponent(state.currentProject.id)}/backup`,
        { method: "POST" }
      );
      const bkp = res.backup;
      const box = $("backup-result");
      clearEl(box);
      box.classList.remove("hidden");
      box.appendChild(
        el("div", {}, [
          el("strong", {
            text: `バックアップを作成しました（答案画像 ${bkp.asset_count}枚 / 参考画像 ${bkp.ref_asset_count}枚 / ${formatBytes(bkp.size_bytes)}）`,
          }),
          el("div", { className: "small", text: `保存先: ${bkp.path}` }),
          el("div", { style: "margin-top:6px;" }, [
            el("a", {
              className: "btn btn-sm btn-primary",
              href: bkp.download_url,
              download: bkp.filename,
              text: `${bkp.filename} をダウンロード`,
            }),
          ]),
        ])
      );
      await refreshExportView();
      $("backup-result").classList.remove("hidden");
      showToast("バックアップZIPを作成しました。", "success");
    } catch (err) {
      showToast(err.message, "error");
    }
  }

  async function handleRestoreSubmit(fileInput, nameInput) {
    const file = fileInput.files?.[0];
    if (!file) {
      showToast("バックアップZIPを選択してください。", "error");
      return;
    }
    const fd = new FormData();
    fd.append("file", file);
    if (nameInput.value.trim()) {
      fd.append("name", nameInput.value.trim());
    }
    try {
      const res = await apiRequest("/api/projects/restore", {
        method: "POST",
        body: fd,
      });
      fileInput.value = "";
      nameInput.value = "";
      await loadProjectsList();
      const restored = res.project;
      openModal({
        title: "バックアップから復元しました",
        bodyNodes: [
          el("p", {
            text: `新しいプロジェクト「${restored.name}」（ID: ${restored.id}）として復元しました。既存プロジェクトは変更されていません。`,
          }),
        ],
        actions: [
          { label: "このまま閉じる", className: "btn btn-secondary", onClick: closeModal },
          {
            label: "復元したプロジェクトを開く",
            className: "btn btn-primary",
            onClick: () => {
              closeModal();
              openProject(restored.id, "grading");
            },
          },
        ],
      });
    } catch (err) {
      showToast(err.message, "error");
    }
  }

  // ---------------------------------------------------------------------------
  // Draggable Splitter (Center / Right pane width adjustment)
  // ---------------------------------------------------------------------------
  function initSplitter() {
    const savedWidth = localStorage.getItem("lg_right_pane_width");
    if (savedWidth) {
      const num = parseInt(savedWidth, 10);
      if (num >= 300 && num <= 860) {
        document.documentElement.style.setProperty("--right-pane-width", `${num}px`);
      }
    }

    const splitter = $("pane-splitter");
    let resizing = false;

    splitter.addEventListener("pointerdown", (e) => {
      resizing = true;
      splitter.classList.add("active");
      splitter.setPointerCapture(e.pointerId);
      e.preventDefault();
    });

    splitter.addEventListener("pointermove", (e) => {
      if (!resizing) return;
      const bodyRect = $("grading-split").getBoundingClientRect();
      const newWidth = Math.max(300, Math.min(860, Math.round(bodyRect.right - e.clientX)));
      document.documentElement.style.setProperty("--right-pane-width", `${newWidth}px`);
      localStorage.setItem("lg_right_pane_width", String(newWidth));
    });

    const endResize = () => {
      if (!resizing) return;
      resizing = false;
      splitter.classList.remove("active");
    };
    splitter.addEventListener("pointerup", endResize);
    splitter.addEventListener("pointercancel", endResize);
  }

  // ---------------------------------------------------------------------------
  // Event Binding
  // ---------------------------------------------------------------------------
  function bindEvents() {
    // Modal close
    $("modal-close").addEventListener("click", closeModal);
    $("modal-backdrop").addEventListener("click", (e) => {
      if (e.target === $("modal-backdrop")) closeModal();
    });

    // Storage info modal
    $("btn-storage-info").addEventListener("click", () => {
      const info = state.systemInfo;
      const nodes = [
        el("p", { text: "答案・学生情報・模範解答・得点・コメントはすべてこのPC内にのみ保存されます。" }),
        el("div", { className: "stack-form" }, [
          el("div", {}, [el("strong", { text: "データ保存先: " }), el("code", { text: info?.data_dir || "-" })]),
          state.currentProjectDir
            ? el("div", {}, [
                el("strong", { text: "現在のプロジェクト: " }),
                el("code", { text: state.currentProjectDir }),
              ])
            : null,
          el("div", {}, [
            el("strong", { text: "待受アドレス: " }),
            el("code", { text: `${info?.host || "127.0.0.1"}:${info?.port || 8765}（ローカル限定）` }),
          ]),
          info?.limits
            ? el("div", {
                className: "muted small",
                text: `取り込み上限設定: 1ファイル ${formatBytes(info.limits.max_file_bytes)} / 1回 ${info.limits.max_import_files}件 / 合計 ${formatBytes(info.limits.max_import_total_bytes)}`,
              })
            : null,
        ]),
      ];
      openModal({ title: "保存場所と動作環境", bodyNodes: nodes });
    });

    // Switch project
    $("btn-switch-project").addEventListener("click", async () => {
      if (state.activeTab === "grading") {
        const ok = await flushPendingSave();
        if (!ok) {
          showToast("未保存変更を保存できないためプロジェクト切替を中止しました。", "error");
          return;
        }
      }
      setActiveView("projects");
      await loadProjectsList();
    });

    // Main nav tabs
    document.querySelectorAll(".nav-tab").forEach((btn) => {
      btn.addEventListener("click", () => switchTab(btn.dataset.tab));
    });

    // Create project (assignment)
    $("form-create-project").addEventListener("submit", async (e) => {
      e.preventDefault();
      const subjectName = ($("new-project-subject")?.value || "").trim();
      const name = $("new-project-name").value.trim();
      const totalMaxScore = ($("new-project-total-max")?.value || "20").trim() || "20";
      const autoEqualPoints = $("new-project-auto-equal") ? $("new-project-auto-equal").checked : true;
      const isDemo = $("new-project-demo").checked;
      if (!name) return;
      try {
        const res = await apiRequest("/api/projects", {
          method: "POST",
          body: {
            subject_name: subjectName,
            name,
            total_max_score: totalMaxScore,
            auto_equal_points: autoEqualPoints,
            is_demo: isDemo,
          },
        });
        $("new-project-name").value = "";
        $("new-project-demo").checked = false;
        await openProject(res.project.id, "questions");
        showToast("課題を作成しました。", "success");
      } catch (err) {
        showToast(err.message, "error");
      }
    });

    // Home multi-project selection & combined export
    $("btn-select-real-projects").addEventListener("click", () => {
      state.selectedProjectIds.clear();
      for (const p of state.projects) {
        if (!p.is_demo) state.selectedProjectIds.add(p.id);
      }
      renderProjectList();
    });
    $("btn-clear-project-sel").addEventListener("click", () => {
      state.selectedProjectIds.clear();
      renderProjectList();
    });
    $("btn-combined-xlsx").addEventListener("click", () => doCombinedExport("xlsx", "summary"));
    $("btn-combined-csv-sum").addEventListener("click", () => doCombinedExport("csv", "summary"));
    $("btn-combined-csv-det").addEventListener("click", () => doCombinedExport("csv", "detail"));

    // Home restore
    $("form-home-restore").addEventListener("submit", async (e) => {
      e.preventDefault();
      await handleRestoreSubmit($("home-restore-file"), $("home-restore-name"));
    });

    // Tab restore
    $("form-tab-restore").addEventListener("submit", async (e) => {
      e.preventDefault();
      await handleRestoreSubmit($("tab-restore-file"), $("tab-restore-name"));
    });

    // Grading filters & sort
    $("filter-question").addEventListener("change", async (e) => {
      const ok = await flushPendingSave();
      if (!ok) {
        e.target.value = state.filterQuestionId;
        showToast("未保存変更の保存に失敗したためフィルター変更を中止しました。", "error");
        return;
      }
      state.filterQuestionId = e.target.value;
      e.target.blur();
      await loadGradingAnswers({ keepCurrentId: state.currentAnswerId });
    });

    $("sort-mode").addEventListener("change", async (e) => {
      const ok = await flushPendingSave();
      if (!ok) {
        e.target.value = state.sortMode;
        showToast("未保存変更の保存に失敗したため並び替えを中止しました。", "error");
        return;
      }
      state.sortMode = e.target.value;
      e.target.blur();
      await loadGradingAnswers({ keepCurrentId: state.currentAnswerId });
    });

    $("filter-status").addEventListener("change", async (e) => {
      const ok = await flushPendingSave();
      if (!ok) {
        e.target.value = state.filterStatus;
        showToast("未保存変更の保存に失敗したためフィルター変更を中止しました。", "error");
        return;
      }
      state.filterStatus = e.target.value;
      e.target.blur();
      await loadGradingAnswers({ keepCurrentId: state.currentAnswerId });
    });

    $("btn-unassigned-alert").addEventListener("click", () => switchTab("import"));

    // Retry save button
    $("btn-retry-save").addEventListener("click", () => {
      const ans = getCurrentAnswer();
      if (ans) saveAnswerForm({ targetStatus: ans.status, isAuto: false });
    });

    // Rubric expand & collapse toggle
    $("btn-expand-rubric").addEventListener("click", openExpandedRubricModal);
    $("btn-toggle-rubric").addEventListener("click", () => {
      const body = $("rubric-body");
      const box = body.closest(".rubric-box");
      const collapsed = body.classList.toggle("hidden");
      if (box) box.classList.toggle("collapsed", collapsed);
      $("btn-toggle-rubric").textContent = collapsed ? "開く" : "折りたたむ";
    });

    // Viewer controls
    $("btn-fit").addEventListener("click", fitViewerToStage);
    $("btn-actual").addEventListener("click", actualSizeViewer);
    $("btn-zoom-in").addEventListener("click", () => zoomViewer(1.2));
    $("btn-zoom-out").addEventListener("click", () => zoomViewer(1 / 1.2));
    $("btn-rot-left").addEventListener("click", () => rotateViewer(-90));
    $("btn-rot-right").addEventListener("click", () => rotateViewer(90));
    $("btn-prev-page").addEventListener("click", () => moveRelativePage(-1));
    $("btn-next-page").addEventListener("click", () => moveRelativePage(1));
    $("btn-swap-page-prev").addEventListener("click", () => swapCurrentAnswerPage(-1));
    $("btn-swap-page-next").addEventListener("click", () => swapCurrentAnswerPage(1));

    // Viewer pan & wheel zoom
    const stage = $("viewer-stage");
    stage.addEventListener("pointerdown", (e) => {
      if (e.button !== 0 || $("viewer-transform").classList.contains("hidden")) return;
      state.viewer.dragging = true;
      state.viewer.dragStartX = e.clientX;
      state.viewer.dragStartY = e.clientY;
      state.viewer.dragOrigTx = state.viewer.tx;
      state.viewer.dragOrigTy = state.viewer.ty;
      stage.classList.add("dragging");
      stage.setPointerCapture(e.pointerId);
      e.preventDefault();
    });
    stage.addEventListener("pointermove", (e) => {
      if (!state.viewer.dragging) return;
      state.viewer.tx = state.viewer.dragOrigTx + (e.clientX - state.viewer.dragStartX);
      state.viewer.ty = state.viewer.dragOrigTy + (e.clientY - state.viewer.dragStartY);
      applyViewerTransform();
    });
    const stopDrag = () => {
      state.viewer.dragging = false;
      stage.classList.remove("dragging");
    };
    stage.addEventListener("pointerup", stopDrag);
    stage.addEventListener("pointercancel", stopDrag);
    stage.addEventListener(
      "wheel",
      (e) => {
        if ($("viewer-transform").classList.contains("hidden")) return;
        e.preventDefault();
        zoomViewer(e.deltaY < 0 ? 1.12 : 1 / 1.12);
      },
      { passive: false }
    );

    // Auto-advance toggle
    const autoChk = $("chk-auto-advance");
    autoChk.checked = state.autoAdvance;
    autoChk.addEventListener("change", (e) => {
      state.autoAdvance = e.target.checked;
      localStorage.setItem("lg_auto_advance", String(state.autoAdvance));
    });

    // IME composition tracking on form fields
    for (const id of ["grade-score", "grade-comment"]) {
      const field = $(id);
      field.addEventListener("compositionstart", () => {
        state.imeComposing = true;
      });
      field.addEventListener("compositionend", () => {
        state.imeComposing = false;
      });
      field.addEventListener("input", () => {
        if (!state.currentAnswerId) return;
        if (id === "grade-comment") {
          syncCommentDrawerUI(field.value);
        }
        markFormDirty();
        scheduleAutosave();
      });
      field.addEventListener("blur", () => {
        if (!state.currentAnswerId || !state.dirty) return;
        const ans = getCurrentAnswer();
        if (ans) saveAnswerForm({ targetStatus: ans.status, isAuto: true });
      });
    }

    // Score field Enter -> Confirm partial score (△) & advance; Escape -> exit input focus cleanly
    $("grade-score").addEventListener("keydown", (e) => {
      if (e.key === "Enter") {
        if (e.isComposing || state.imeComposing || e.keyCode === 229) {
          return;
        }
        e.preventDefault();
        confirmManualScore();
      } else if (e.key === "Escape") {
        e.preventDefault();
        const ans = getCurrentAnswer();
        state.pendingTriangleMode = false;
        if (ans) populateGradeForm(ans);
        $("grade-score").blur();
      }
    });
    $("btn-confirm-score").addEventListener("click", confirmManualScore);

    // Global keyboard shortcuts (1:◯ 2:△ 3:× 0:保留, 4/6: prev/next answer, ←/→: prev/next image page)
    document.addEventListener("keydown", (e) => {
      if (state.activeTab !== "grading") return;
      if (e.isComposing || state.imeComposing || e.keyCode === 229) return;
      if (!$("modal-backdrop").classList.contains("hidden")) return;

      if (e.altKey && !e.ctrlKey && !e.shiftKey && e.key === "ArrowLeft") {
        e.preventDefault();
        moveRelativeAnswer(-1);
        return;
      }
      if (e.altKey && !e.ctrlKey && !e.shiftKey && e.key === "ArrowRight") {
        e.preventDefault();
        moveRelativeAnswer(1);
        return;
      }

      const tag = (document.activeElement?.tagName || "").toUpperCase();
      const inInput = tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT";
      if (!inInput && !e.altKey && !e.ctrlKey && !e.metaKey && state.currentAnswerId) {
        if (e.key === "1") {
          e.preventDefault();
          gradeWithCircle();
        } else if (e.key === "2") {
          e.preventDefault();
          activateTriangleInput();
        } else if (e.key === "3") {
          e.preventDefault();
          gradeWithCross();
        } else if (e.key === "0") {
          e.preventDefault();
          state.pendingTriangleMode = false;
          finalizeAndAdvance("hold", "");
        } else if (e.key === "4") {
          e.preventDefault();
          moveRelativeAnswer(-1);
        } else if (e.key === "6") {
          e.preventDefault();
          moveRelativeAnswer(1);
        } else if (e.key === "ArrowLeft") {
          e.preventDefault();
          moveRelativePage(-1);
        } else if (e.key === "ArrowRight") {
          e.preventDefault();
          moveRelativePage(1);
        }
      }
    });

    // Grading ◯ / △ / × / 保留 buttons
    $("btn-mark-circle").addEventListener("click", gradeWithCircle);
    $("btn-mark-triangle").addEventListener("click", activateTriangleInput);
    $("btn-mark-cross").addEventListener("click", gradeWithCross);
    $("btn-mark-hold").addEventListener("click", () => {
      state.pendingTriangleMode = false;
      finalizeAndAdvance("hold", "");
    });
    $("btn-reset-ungraded").addEventListener("click", () => {
      state.pendingTriangleMode = false;
      saveAnswerForm({ targetStatus: "ungraded", targetGradeMark: "", targetScore: "", isAuto: false });
    });
    $("btn-prev-answer").addEventListener("click", () => moveRelativeAnswer(-1));
    $("btn-next-answer").addEventListener("click", () => moveRelativeAnswer(1));

    // Import form
    $("form-import").addEventListener("submit", async (e) => {
      e.preventDefault();
      const input = $("import-files-input");
      if (!input.files || input.files.length === 0) return;

      const fd = new FormData();
      for (const f of input.files) {
        fd.append("files", f);
      }
      const excludeRaw = ($("import-pdf-exclude-from")?.value || "").trim();
      if (excludeRaw !== "") {
        const excludeVal = parseInt(excludeRaw, 10);
        if (!Number.isNaN(excludeVal) && excludeVal >= 0) {
          fd.append("max_pdf_pages", excludeVal === 0 ? "0" : String(Math.max(1, excludeVal - 1)));
        }
      }
      $("btn-do-import").disabled = true;
      $("import-progress").classList.remove("hidden");
      $("import-progress-text").textContent = `${input.files.length}件のファイルを取り込み・検証中...`;

      try {
        const res = await apiRequest(
          `/api/projects/${encodeURIComponent(state.currentProject.id)}/import`,
          { method: "POST", body: fd }
        );
        state.currentProject.stats = res.stats;
        input.value = "";
        renderImportReport(res.report);
        await loadImagesList();
        showToast(
          `取り込み完了: 成功 ${res.report.imported_count}件 / エラー ${res.report.error_count}件`,
          res.report.error_count > 0 ? "info" : "success"
        );
      } catch (err) {
        showToast(err.message, "error");
      } finally {
        $("btn-do-import").disabled = false;
        $("import-progress").classList.add("hidden");
      }
    });

    // Add student
    $("form-add-student").addEventListener("submit", async (e) => {
      e.preventDefault();
      const label = $("stu-label").value.trim();
      if (!label) return;
      try {
        const res = await apiRequest(
          `/api/projects/${encodeURIComponent(state.currentProject.id)}/students`,
          {
            method: "POST",
            body: {
              label,
              student_number: $("stu-number").value.trim(),
              full_name: $("stu-fullname").value.trim(),
            },
          }
        );
        state.students = res.students;
        state.currentProject.stats = res.stats;
        $("stu-label").value = "";
        $("stu-number").value = "";
        $("stu-fullname").value = "";
        renderStudentList();
        populateAssignDropdowns();
        showToast(`学生「${res.student.label}」を追加しました。`, "success");
      } catch (err) {
        showToast(err.message, "error");
      }
    });

    // Image filter & selection controls
    $("img-filter").addEventListener("change", (e) => {
      state.imageFilter = e.target.value;
      loadImagesList();
    });
    $("btn-select-all-imgs").addEventListener("click", () => {
      for (const img of state.images) state.selectedImageIds.add(img.id);
      renderImageGrid();
    });
    $("btn-clear-img-sel").addEventListener("click", () => {
      state.selectedImageIds.clear();
      renderImageGrid();
    });
    $("btn-assign-selected").addEventListener("click", () => assignSelectedImages(false));
    $("btn-unassign-selected").addEventListener("click", () => unassignSelectedImages(false));
    $("btn-delete-selected-imgs").addEventListener("click", () => deleteSelectedImages(false, false));
    $("btn-auto-assign-preview").addEventListener("click", openAutoAssignModal);
    $("btn-open-project-roster")?.addEventListener("click", () => {
      if (!state.currentProject) return;
      openSubjectRosterModal(state.currentProject.subject_name || "", {
        onSaved: loadSubmissionStatus,
      });
    });

    // Answer pages filter controls (student / question / instant text search)
    $("pages-filter-student")?.addEventListener("change", (e) => {
      state.pagesFilterStudentId = e.target.value;
      renderAnswerPagesList();
    });
    $("pages-filter-question")?.addEventListener("change", (e) => {
      state.pagesFilterQuestionId = e.target.value;
      renderAnswerPagesList();
    });
    $("pages-filter-query")?.addEventListener("input", (e) => {
      state.pagesFilterQuery = e.target.value;
      renderAnswerPagesList();
    });
    $("btn-pages-filter-clear")?.addEventListener("click", () => {
      state.pagesFilterStudentId = "";
      state.pagesFilterQuestionId = "";
      state.pagesFilterQuery = "";
      if ($("pages-filter-student")) $("pages-filter-student").value = "";
      if ($("pages-filter-question")) $("pages-filter-question").value = "";
      if ($("pages-filter-query")) $("pages-filter-query").value = "";
      renderAnswerPagesList();
    });

    // Project points policy (20 / N equal distribution) & bulk question creator
    $("form-project-points").addEventListener("submit", async (e) => {
      e.preventDefault();
      if (!state.currentProject) return;
      try {
        const res = await apiRequest(
          `/api/projects/${encodeURIComponent(state.currentProject.id)}`,
          {
            method: "PATCH",
            body: {
              total_max_score: $("proj-total-max").value.trim(),
              auto_equal_points: $("proj-auto-equal").checked,
            },
          }
        );
        state.currentProject = res.project;
        state.questions = res.questions;
        populateGradingQuestionFilter();
        renderQuestionsView();
        showToast("配点設定を更新しました。", "success");
      } catch (err) {
        showToast(err.message, "error");
      }
    });

    $("proj-auto-equal").addEventListener("change", () => {
      $("form-project-points").requestSubmit();
    });

    $("form-bulk-questions").addEventListener("submit", async (e) => {
      e.preventDefault();
      if (!state.currentProject) return;
      const count = parseInt($("bulk-q-count").value, 10);
      if (!count || count < 1 || count > 50) return;
      try {
        const res = await apiRequest(
          `/api/projects/${encodeURIComponent(state.currentProject.id)}/questions/bulk`,
          { method: "POST", body: { count } }
        );
        state.questions = res.questions;
        state.currentProject.stats = res.stats;
        populateGradingQuestionFilter();
        renderQuestionsView();
        showToast(`${count}問を追加し、配点を更新しました。`, "success");
      } catch (err) {
        showToast(err.message, "error");
      }
    });

    // Question editor
    $("btn-new-question").addEventListener("click", resetQuestionForm);
    $("btn-q-cancel").addEventListener("click", resetQuestionForm);
    $("form-question").addEventListener("submit", async (e) => {
      e.preventDefault();
      const qid = $("q-id").value;
      const payload = {
        name: $("q-name").value.trim(),
        prompt: $("q-prompt").value,
        model_answer: $("q-model-answer").value,
        rubric: $("q-rubric").value,
        reference_info: $("q-ref-info").value.trim(),
      };
      if (!state.currentProject?.auto_equal_points) {
        payload.max_score = $("q-max-score").value.trim();
      }
      $("q-form-error").classList.add("hidden");

      try {
        let res;
        if (qid) {
          res = await apiRequest(
            `/api/projects/${encodeURIComponent(state.currentProject.id)}/questions/${encodeURIComponent(qid)}`,
            { method: "PATCH", body: payload }
          );
          showToast("設問を更新しました。", "success");
        } else {
          res = await apiRequest(
            `/api/projects/${encodeURIComponent(state.currentProject.id)}/questions`,
            { method: "POST", body: payload }
          );
          showToast("設問を追加しました。", "success");
        }
        state.questions = res.questions;
        populateGradingQuestionFilter();
        renderPointsPolicyBox();
        loadQuestionIntoForm(res.question);
        renderQuestionList();
      } catch (err) {
        let detail = err.message;
        if (err.status === 409 && err.data?.conflicts) {
          const lines = err.data.conflicts.map(
            (c) => `・${c.student_label}: 現在 ${c.score}点（${STATUS_LABELS[c.status] || c.status}）`
          );
          detail = `${err.message}\n${lines.join("\n")}`;
        }
        $("q-form-error").textContent = detail;
        $("q-form-error").classList.remove("hidden");
      }
    });

    // Reference image upload
    $("form-ref-image").addEventListener("submit", async (e) => {
      e.preventDefault();
      const qid = $("q-id").value;
      const inp = $("ref-image-input");
      if (!qid || !inp.files || inp.files.length === 0) return;
      const fd = new FormData();
      for (const f of inp.files) fd.append("files", f);
      try {
        const res = await apiRequest(
          `/api/projects/${encodeURIComponent(state.currentProject.id)}/questions/${encodeURIComponent(qid)}/ref-images`,
          { method: "POST", body: fd }
        );
        state.questions = res.questions;
        inp.value = "";
        const updated = getQuestionById(qid);
        if (updated) loadQuestionIntoForm(updated);
        renderQuestionList();
        showToast(`参考画像を${res.added.length}枚追加しました。`, "success");
      } catch (err) {
        showToast(err.message, "error");
      }
    });

    // Preset comments add
    $("form-add-preset").addEventListener("submit", async (e) => {
      e.preventDefault();
      const text = $("preset-new-text").value.trim();
      if (!text) return;
      try {
        const res = await apiRequest(
          `/api/projects/${encodeURIComponent(state.currentProject.id)}/preset-comments`,
          { method: "POST", body: { text } }
        );
        state.presetComments = res.preset_comments;
        $("preset-new-text").value = "";
        renderPresetManageList();
        renderPresetChips();
      } catch (err) {
        showToast(err.message, "error");
      }
    });

    // Export & Backup buttons
    $("btn-export-csv").addEventListener("click", () => doExport("csv"));
    $("btn-export-xlsx").addEventListener("click", () => doExport("xlsx"));
    $("btn-create-backup").addEventListener("click", doCreateBackup);

    // Unsaved changes guard before closing tab/browser
    window.addEventListener("beforeunload", (e) => {
      if (state.dirty || state.saveState === "saving" || state.saveState === "error") {
        e.preventDefault();
        e.returnValue = "";
      }
    });
  }

  // ---------------------------------------------------------------------------
  // Bootstrap
  // ---------------------------------------------------------------------------
  async function init() {
    initSplitter();
    bindEvents();
    await loadSystemInfo();
    await loadProjectsList();
  }

  init();
})();
