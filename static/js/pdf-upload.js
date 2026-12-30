// A file input whose PDF is read as it is chosen, to fill in the form it is in: a purchase's
// (purchase-pdf.js) or a contract's (contract-pdf.js, setup-pdf.js, wad/_contract_upload.html). `file` names in
// data-reads where the PDF is sent, and stands in #file-field, with #pdf-notice under it.
//
// `fill` is given what the PDF says, values and the words they were read from by the fields' names,
// and answers `count`, how many fields it filled, and `notes`, what it has to add to the answer's
// own. It is given nothing as another file is chosen, or none, to take away what the last PDF filled
// in, so one document's details never stay beside another's; `reading` is then whether another's are on
// their way. `notRead` is called where none come. The notice says that the form was
// filled in and what to know of the document, a line each, or that it can't be read.
window.readsPdf = (file, fill, notRead = () => {}) => {
    const FILLED = 'Filled in from the PDF. Check the details.';
    const NOTHING_FILLED = 'Nothing filled in.';
    const NOT_READ = 'Not read. Choose the PDF again, or enter the details below.';
    const fileField = document.getElementById('file-field');
    const notice = document.getElementById('pdf-notice');

    // Each text on a line of its own; none hides the notice.
    const say = (texts, kind = '') => {
        notice.replaceChildren(...texts.map(text => {
            const line = document.createElement('p');
            line.textContent = text;
            return line;
        }));
        notice.classList.toggle('notice-error', kind === 'error');
        notice.classList.toggle('notice-success', kind === 'success');
        notice.classList.toggle('notice-neutral', kind === 'neutral');
        notice.hidden = !texts.length;
    };

    // A browser says nothing of the same file chosen again, so one to choose again is let go of, but
    // where the form sends it.
    const letGo = () => {
        if (!file.name) file.value = '';
    };

    file.addEventListener('change', async () => {
        feedback.clearFieldErrors(fileField);
        const [pdf] = file.files;
        fill({}, {}, Boolean(pdf));
        if (!pdf) {
            say([]);
            return;
        }

        say(['Reading the PDF.'], 'neutral');
        const sent = new FormData();
        sent.append('file', pdf);
        let answer;
        try {
            const response = await fetch(file.dataset.reads, {
                method: 'POST',
                headers: { 'X-CSRFToken': file.form.elements.csrfmiddlewaretoken.value },
                body: sent,
            });
            answer = await response.json();
        } catch {
            // No answer to read: a lost session's login page, a refused CSRF token, no network.
        }

        // An answer for a file no longer the one chosen is dropped.
        if (file.files[0] !== pdf) return;

        if (!answer) {
            letGo();
            notRead();
            say([NOT_READ], 'error');
            return;
        }
        if (answer.errors) {
            letGo();
            notRead();
            say([]);
            feedback.showFieldErrors(fileField, answer.errors);
            return;
        }

        const { count, notes } = fill(answer.fields, answer.sources);
        if (!count) letGo();
        const toKnow = [...answer.notes, ...notes];
        if (count) say([FILLED, ...toKnow], toKnow.length ? '' : 'success');
        else if (toKnow.length) say(toKnow);
        else say([NOTHING_FILLED], 'neutral');
    });
};
