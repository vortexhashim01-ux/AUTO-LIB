/* ==========================================================================
   AUTOLIB - import preview helpers
   --------------------------------------------------------------------------
   Small progressive enhancement for the mandatory import preview:
   * keeps the "Confirm Import" button disabled while no row is ticked
   * shows how many rows are currently selected for import
   Nothing is ever imported by this script - the librarian still submits the
   form explicitly and the server re-validates every row and duplicate.
   ========================================================================== */
(function () {
  'use strict';

  function init() {
    var form = document.querySelector('[data-confirm-form]');
    if (!form) return;

    var boxes = form.querySelectorAll('input[type="checkbox"][name$="_include"]');
    var button = form.querySelector('[data-confirm-btn]');
    var summary = form.querySelector('[data-selection-summary]');
    var countSpan = button ? button.querySelector('[data-selected-count]') : null;

    function refresh() {
      var selected = 0;
      for (var i = 0; i < boxes.length; i++) {
        if (boxes[i].checked) selected++;
      }
      if (countSpan) countSpan.textContent = selected ? '(' + selected + ')' : '';
      if (summary) {
        summary.textContent = selected === 1
          ? '1 row selected for import.'
          : selected + ' rows selected for import.';
      }
      if (button) button.disabled = selected === 0;
    }

    for (var i = 0; i < boxes.length; i++) {
      boxes[i].addEventListener('change', refresh);
    }
    refresh();
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();
