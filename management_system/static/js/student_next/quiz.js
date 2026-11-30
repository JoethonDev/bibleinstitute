(() => {
    "use strict";

    const form = document.getElementById("quiz-form");
    if (!form) return;

    const questionWrap = form.querySelector(".sn-question-wrap");
    const questions = Array.from(form.querySelectorAll("[data-question-card]"));
    const navButtons = Array.from(form.querySelectorAll("[data-qnav]"));
    const navByNumber = new Map(navButtons.map((button) => [Number(button.dataset.qnav), button]));
    const viewButtons = Array.from(form.querySelectorAll("[data-quiz-view]"));
    const progressOne = form.querySelector("[data-progress-one]");
    const progressAll = form.querySelector("[data-progress-all]");
    const progressNode = document.getElementById("current-question");
    const answeredNode = document.getElementById("answered-count");
    const warningNode = document.getElementById("question-warning");
    const dialog = document.getElementById("unansweredQuestionsFallback");
    const confirmSubmitButton = dialog ? dialog.querySelector("[data-quiz-confirm]") : null;
    const requireAll = form.dataset.requireAll === "1";
    const VIEW_STORAGE_KEY = "sn-exam-view";
    let current = 1;
    let viewMode = "all";
    let answeredCount = 0;
    let confirmedSubmit = false;
    let transitionToken = 0;

    function questionIsAnswered(questionCard) {
        const answerSection = questionCard.querySelector(".answers-section");
        if (!answerSection) return false;
        const choices = answerSection.querySelectorAll('input[type="radio"]');
        if (choices.length) return Array.from(choices).some((input) => input.checked);

        const structured = answerSection.querySelector("[data-structured-answer]");
        if (structured?.dataset.structuredType === "order_events") {
            try {
                const answer = JSON.parse(structured.value || "null");
                const itemCount = answerSection.querySelectorAll("[data-order-item-row]").length;
                return itemCount > 0 && Array.isArray(answer) && answer.length === itemCount
                    && answer.every((item) => typeof item === "string" && item.trim());
            } catch (error) {
                return false;
            }
        }
        if (structured?.dataset.structuredType === "match_related") {
            const matches = answerSection.querySelectorAll("[data-match-select]");
            return matches.length > 0 && Array.from(matches).every((select) => Boolean(select.value.trim()));
        }
        const fields = answerSection.querySelectorAll(
            'input:not([type="hidden"]):not([type="radio"]), textarea, select'
        );
        return fields.length > 0 && Array.from(fields).some((field) => Boolean((field.value || "").trim()));
    }

    function updateQuestionUi(questionCard) {
        const answered = questionIsAnswered(questionCard);
        const wasAnswered = questionCard.hasAttribute("data-answered");
        const number = Number(questionCard.dataset.question);
        const nav = navByNumber.get(number);
        if (nav) nav.classList.toggle("is-answered", answered);
        questionCard.toggleAttribute("data-answered", answered);
        questionCard.querySelectorAll(".sn-option").forEach((label) => {
            label.classList.toggle("is-selected", Boolean(label.querySelector('input[type="radio"]')?.checked));
        });
        if (answered && number === current && warningNode) warningNode.hidden = true;
        if (answered !== wasAnswered) answeredCount += answered ? 1 : -1;
    }

    function updateAnsweredCount() {
        if (answeredNode) answeredNode.textContent = String(answeredCount);
    }

    function getStickyOffset() {
        const examTop = form.querySelector(".sn-exam-top");
        if (examTop) {
            const stickyTop = parseFloat(window.getComputedStyle(examTop).top);
            if (Number.isFinite(stickyTop)) {
                return stickyTop + examTop.getBoundingClientRect().height + 14;
            }
            return Math.max(0, examTop.getBoundingClientRect().bottom) + 14;
        }
        const topBar = document.querySelector(".sn-topbar");
        return topBar ? Math.max(0, topBar.getBoundingClientRect().bottom) + 14 : 16;
    }

    function scrollElementIntoView(target) {
        if (!target || typeof window.scrollTo !== "function") return;
        const targetRect = target.getBoundingClientRect();
        const targetTop = Math.max(0, window.scrollY + targetRect.top - getStickyOffset());
        const reducedMotion = Boolean(
            window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches
        );
        window.scrollTo({
            top: targetTop,
            behavior: reducedMotion ? "auto" : "smooth",
        });
    }

    function focusQuestionCard(questionCard) {
        if (!questionCard || typeof questionCard.focus !== "function") return;
        if (!questionCard.hasAttribute("tabindex")) questionCard.setAttribute("tabindex", "-1");
        try {
            questionCard.focus({ preventScroll: true });
        } catch (_) {
            // Older engines without preventScroll should not interrupt smooth scrolling.
        }
    }

    function animateIncomingQuestion(questionCard) {
        if (!questionCard) return;
        const activeToken = transitionToken;
        questionCard.classList.remove("is-entering");
        // Reflow restarts the entrance keyframe cleanly inside the question container.
        void questionCard.offsetWidth;
        questionCard.classList.add("is-entering");
        const cleanup = () => {
            if (activeToken === transitionToken || questionCard.hidden) {
                questionCard.classList.remove("is-entering");
            }
        };
        questionCard.addEventListener("animationend", cleanup, { once: true });
        window.setTimeout(cleanup, 320);
    }

    function showQuestion(number, checkPrevious, options = {}) {
        if (!questions.length) return;
        const previous = questions[current - 1];
        const next = Math.max(1, Math.min(questions.length, number));
        const changed = next !== current;
        if (checkPrevious && previous && changed && !questionIsAnswered(previous)) {
            if (warningNode) warningNode.hidden = false;
        } else if (warningNode) {
            warningNode.hidden = true;
        }
        current = next;
        transitionToken += 1;
        let incoming = null;
        questions.forEach((questionCard) => {
            const isCurrent = Number(questionCard.dataset.question) === current;
            questionCard.hidden = !isCurrent;
            if (isCurrent) {
                incoming = questionCard;
                if (!questionCard.hasAttribute("tabindex")) questionCard.setAttribute("tabindex", "-1");
            } else {
                questionCard.classList.remove("is-entering");
            }
        });
        navButtons.forEach((button) => button.classList.toggle("is-current", Number(button.dataset.qnav) === current));
        if (progressNode) progressNode.textContent = String(current);
        form.querySelectorAll("[data-quiz-prev]").forEach((button) => { button.disabled = current === 1; });
        form.querySelectorAll("[data-quiz-next]").forEach((button) => { button.disabled = current === questions.length; });

        if (options.animate && changed && incoming) {
            animateIncomingQuestion(incoming);
        }
        if (options.scroll) {
            scrollElementIntoView(questionWrap || incoming);
            if (changed && incoming) focusQuestionCard(incoming);
        }
    }

    function storedViewMode() {
        try {
            return window.localStorage.getItem(VIEW_STORAGE_KEY) === "one" ? "one" : "all";
        } catch (error) {
            return "all";
        }
    }

    function storeViewMode(mode) {
        try {
            window.localStorage.setItem(VIEW_STORAGE_KEY, mode);
        } catch (error) {
            // Storage can be unavailable; the toggle still works for this page.
        }
    }

    function applyViewMode(nextMode, options = {}) {
        viewMode = nextMode === "one" ? "one" : "all";
        const showAll = viewMode === "all";
        form.classList.toggle("is-view-all", showAll);
        viewButtons.forEach((button) => {
            const active = button.dataset.quizView === viewMode;
            button.classList.toggle("is-active", active);
            button.setAttribute("aria-pressed", String(active));
        });
        if (progressOne) progressOne.hidden = showAll;
        if (progressAll) progressAll.hidden = !showAll;
        if (showAll) {
            if (warningNode) warningNode.hidden = true;
            questions.forEach((questionCard) => {
                questionCard.hidden = false;
                questionCard.classList.remove("is-entering");
            });
            navButtons.forEach((button) => button.classList.remove("is-current"));
            if (options.scrollToCurrent) scrollElementIntoView(questions[current - 1]);
        } else {
            showQuestion(current, false, { scroll: options.scroll });
        }
        storeViewMode(viewMode);
    }

    function moveOrderItem(button, direction) {
        const row = button.closest("[data-order-item-row]");
        const list = button.closest("[data-order-item-list]");
        if (!row || !list) return;
        if (direction === "up" && row.previousElementSibling) list.insertBefore(row, row.previousElementSibling);
        else if (direction === "down" && row.nextElementSibling) list.insertBefore(row.nextElementSibling, row);
        window.StudentQuizRuntime?.markDirty(row.closest("[data-question-card]"));
    }

    function showSubmitDialog() {
        const missing = questions.filter((questionCard) => !questionIsAnswered(questionCard)).length;
        const blocked = requireAll && missing > 0;
        const description = document.getElementById("quiz-submit-description");
        if (confirmSubmitButton) confirmSubmitButton.hidden = blocked;
        if (description) {
            const unanswered = missing === 1
                ? form.dataset.unansweredSingular
                : (form.dataset.unansweredPlural || "").replace("__count__", String(missing));
            description.textContent = blocked
                ? `${unanswered} ${form.dataset.requireAllText}`
                : missing
                    ? `${unanswered} ${form.dataset.submitWarningText}`
                    : form.dataset.submitConfirmText;
        }
        if (dialog?.showModal) dialog.showModal();
        else if (blocked) window.alert(form.dataset.requireAllText || "");
        else if (window.confirm(description?.textContent || form.dataset.submitConfirmText)) {
            confirmedSubmit = true;
            form.requestSubmit();
        }
    }

    questions.forEach(updateQuestionUi);
    updateAnsweredCount();
    applyViewMode(storedViewMode());
    form.addEventListener("studentquiz:answerchanged", (event) => {
        if (!event.detail?.questionCard) return;
        updateQuestionUi(event.detail.questionCard);
        updateAnsweredCount();
    });
    form.querySelectorAll('[data-action="move-order-up"], [data-action="move-order-down"]')
        .forEach((button) => button.addEventListener("click", (event) => {
            event.preventDefault();
            moveOrderItem(button, button.dataset.action === "move-order-up" ? "up" : "down");
        }));
    form.querySelectorAll("[data-flag-question]").forEach((button) => {
        button.addEventListener("click", () => {
            const flagged = button.classList.toggle("is-flagged");
            button.setAttribute("aria-pressed", String(flagged));
        });
    });
    form.querySelectorAll("[data-quiz-prev]").forEach((button) => {
        button.addEventListener("click", () => showQuestion(current - 1, true, { animate: true, scroll: true }));
    });
    form.querySelectorAll("[data-quiz-next]").forEach((button) => {
        button.addEventListener("click", () => showQuestion(current + 1, true, { animate: true, scroll: true }));
    });
    navButtons.forEach((button) => {
        button.addEventListener("click", () => {
            const number = Number(button.dataset.qnav);
            if (viewMode === "all") {
                current = Math.max(1, Math.min(questions.length, number));
                scrollElementIntoView(questions[current - 1]);
                focusQuestionCard(questions[current - 1]);
                return;
            }
            showQuestion(number, true, { animate: true, scroll: true });
        });
    });
    viewButtons.forEach((button) => {
        button.addEventListener("click", () => {
            if (button.dataset.quizView === viewMode) return;
            applyViewMode(button.dataset.quizView, { scroll: true, scrollToCurrent: true });
        });
    });
    form.querySelector("[data-quiz-submit]")?.addEventListener("click", (event) => {
        event.preventDefault();
        showSubmitDialog();
    });
    dialog?.querySelector("[data-quiz-cancel]")?.addEventListener("click", () => dialog.close());
    dialog?.querySelector("[data-quiz-confirm]")?.addEventListener("click", () => {
        confirmedSubmit = true;
        dialog.close();
        form.requestSubmit();
    });
    dialog?.addEventListener("click", (event) => { if (event.target === dialog) dialog.close(); });
    document.addEventListener("keydown", (event) => {
        if (event.key === "Escape" && dialog?.open) dialog.close();
    });
    form.addEventListener("submit", (event) => {
        if (confirmedSubmit) return;
        if (questions.some((questionCard) => !questionIsAnswered(questionCard))) {
            event.preventDefault();
            showSubmitDialog();
        }
    });
})();
