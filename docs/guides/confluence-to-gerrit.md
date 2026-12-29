# Move one Confluence page to Gerrit

Move a page when a task needs it, not whole spaces. Afterwards the page has one source: a
markdown file in Gerrit. The same Confluence page shows that file through its ADO mirror.

The template turns one page into clean markdown with the
[Obsidian Web Clipper](https://obsidian.md/help/web-clipper) browser extension. It was tested
with version 1.8.6 of the clipper's code on an invented page with Confluence's markup, not on
a real server. So try one page first, from step 1 to step 5.

## Set up once

1. In [`confluence-page-clipper.json`](confluence-to-gerrit/confluence-page-clipper.json),
   replace both `CONFLUENCE-SERVER` with your server's name. If your Confluence address has a path after the
   server name (such as `/confluence`), put it only into the trigger, not into the `replace` part.
2. Import the file in the clipper's settings, under Templates. The clipper then picks it for
   every page of that server.
3. In the clipper's settings, leave **Interpreter** off. It sends the page to an AI provider,
   which would bypass the classification below.
4. In Obsidian's settings under "Files and links", turn off `[[Wikilinks]]` and set new
   links to "Relative path to file".

## For each page

1. **Clip.** Open the page in view mode and clip it. The file has the title, the space, the
   page ID, the date, an empty `owner_team` and `classification: not-classified`.
2. **Fetch the images.** Run Obsidian's command "Download attachments for current file" and
   open one of the images. If it is a login page, download the images in the browser instead.
3. **Clean up.** Look for the marks in the table below, and delete what is out of date.
   Links to other pages still hold your server's name, and their text is the title of a page
   that may be restricted.
4. **Review.** Upload the file and its images to Gerrit. The owner sets `owner_team` and
   `classification` there. Nobody merges a page that is still `not-classified`.
5. **Show it in Confluence.** After the merge, replace the body of the *same* page with the
   block that shows the file from the ADO mirror, so that old links keep working. Restrict
   editing and add the line "Edit this page in Gerrit". Check who can see it: if Confluence
   reads ADO with one shared account, everyone who can open the page sees the file.

| In the file | Meaning |
| --- | --- |
| `(person)` | A mention of a person was removed. Names typed as plain text are still there |
| `DONE:` and `TODO:` in a list | Confluence checkboxes |
| `TODO: a diagram or embedded view was not copied` | Redraw it as text, for example in Mermaid, or add a picture |
| Text under a bold line | Expandable sections and warning boxes are opened, with their title in bold |

Comments, attachments that are only listed, page history and labels are not copied. Lists that Confluence
builds itself (task reports, child pages) are copied as they looked on that day: delete them.
