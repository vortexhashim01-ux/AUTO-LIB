/* ==========================================================================
   AUTOLIB - record selection + delete helpers
   --------------------------------------------------------------------------
   Adds the checkbox selection behaviour and the "Delete Selected" action to
   any table marked with  data-bulk-section="<section>".

   It never deletes anything by itself: every deletion is posted to the
   server route with the exact identifiers that were selected, and the server
   re-validates them (relationships, permissions, CSRF).
   ========================================================================== */
(function () {
  'use strict';

  function labelsFor(boxes) {
    var labels = [];
    for (var i = 0; i < boxes.length; i++) {
      if (!boxes[i].checked) continue;
      labels.push(boxes[i].getAttribute('data-label') ||
                  boxes[i].value);
    }
    return labels;
  }

  function preview(labels, limit) {
    var shown = labels.slice(0, limit).join('\n');
    if (labels.length > limit) {
      shown += '\n... and ' + (labels.length - limit) + ' more';
    }
    return shown;
  }

  function postDelete(action, section, csrf, ids, next) {
    var form = document.createElement('form');
    form.method = 'post';
    form.action = action;
    form.style.display = 'none';

    function field(name, value) {
      var input = document.createElement('input');
      input.type = 'hidden';
      input.name = name;
      input.value = value;
      form.appendChild(input);
    }

    field('csrf_token', csrf);
    field('section', section);
    field('next', next);
    for (var i = 0; i < ids.length; i++) field('ids', ids[i]);

    document.body.appendChild(form);
    form.submit();
  }

  function setupTable(table) {
    var section = table.getAttribute('data-bulk-section');
    var toolbar = document.querySelector(
      '.bulk-delete[data-section="' + section + '"]');
    var summary = document.querySelector(
      '.bulk-summary[data-section="' + section + '"]');
    if (!toolbar) return;

    var boxes = table.querySelectorAll('tbody input.row-select');
    var selectAll = table.querySelector('thead input.row-select-all');
    var countLabel = toolbar.querySelector('.bulk-count');
    if (!boxes.length) return;

    function selected() {
      var picked = [];
      for (var i = 0; i < boxes.length; i++) {
        if (boxes[i].checked) picked.push(boxes[i]);
      }
      return picked;
    }

    function refresh() {
      var picked = selected();
      var total = picked.length;

      for (var i = 0; i < boxes.length; i++) {
        var row = boxes[i].closest ? boxes[i].closest('tr') : null;
        if (row) row.classList.toggle('is-selected', boxes[i].checked);
      }

      toolbar.disabled = total === 0;
      if (countLabel) {
        countLabel.textContent = total ? '(' + total + ')' : '';
        countLabel.hidden = total === 0;
      }
      if (summary) {
        summary.textContent = total === 1
          ? '1 record selected'
          : total + ' records selected';
        summary.hidden = total === 0;
      }
      if (selectAll) {
        selectAll.checked = total > 0 && total === boxes.length;
        selectAll.indeterminate = total > 0 && total < boxes.length;
      }
    }

    for (var i = 0; i < boxes.length; i++) {
      boxes[i].addEventListener('change', refresh);
    }
    if (selectAll) {
      selectAll.addEventListener('change', function () {
        var state = selectAll.checked;
        for (var j = 0; j < boxes.length; j++) boxes[j].checked = state;
        refresh();
      });
    }

    toolbar.addEventListener('click', function () {
      var picked = selected();
      if (!picked.length) return;

      var ids = [];
      for (var j = 0; j < picked.length; j++) ids.push(picked[j].value);

      var labels = labelsFor(boxes);
      var message = '';
      if (section === 'issued') {
        message += 'Active loans cannot be deleted - process the return '
          + 'first.\n\n';
      }
      message += 'Are you sure you want to permanently delete '
        + (ids.length === 1 ? 'this selected record?' : 'these '
           + ids.length + ' selected records?')
        + '\n\n' + preview(labels, 5)
        + '\n\nThis cannot be undone.';

      if (!window.confirm(message)) return;
      toolbar.disabled = true;
      postDelete(toolbar.getAttribute('data-action'), section,
                 toolbar.getAttribute('data-csrf'), ids,
                 window.location.pathname + window.location.search);
    });

    refresh();
  }

  function setupRowButtons() {
    var buttons = document.querySelectorAll('button.row-delete');
    for (var i = 0; i < buttons.length; i++) {
      buttons[i].addEventListener('click', function () {
        var button = this;
        var label = button.getAttribute('data-label') || 'this record';
        if (!window.confirm('Permanently delete this record?\n\n' + label +
                            '\n\nThis cannot be undone.')) {
          return;
        }
        button.disabled = true;
        postDelete(button.getAttribute('data-action'),
                   button.getAttribute('data-section'),
                   button.getAttribute('data-csrf'),
                   [button.getAttribute('data-id')],
                   window.location.pathname + window.location.search);
      });
    }
  }

  function init() {
    var tables = document.querySelectorAll('table[data-bulk-section]');
    for (var i = 0; i < tables.length; i++) setupTable(tables[i]);
    setupRowButtons();
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();
