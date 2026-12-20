#!/bin/sh
set -e
# Until gunicorn replaces it, this shell is the container's first process, which ignores a stop signal it has no
# handler for: a stop during the migrations would wait out the stop timeout and kill them. With the handler the
# command in progress finishes, then the shell exits.
trap 'exit 143' TERM INT

python manage.py migrate --noinput
python manage.py collectstatic --noinput

# The demo seeds every account it creates with a history converted at NBP's rates, which it keeps.
# Fetched as it starts, so signing up does not wait on NBP: about 40 rates, a few seconds when NBP
# answers promptly. Given 15 seconds at most, so a slow or silent NBP cannot hold the instance
# back from starting; what was fetched by then is kept, and the sign-ups fetch the rest.
if [ "${WAD_DEMO:-0}" = "1" ]; then
    timeout 15 python manage.py fetch_demo_rates || true
fi

# One worker process with four threads, so a request waiting on the JPK gateway, KSeF, NBP
# or a mail server holds one thread while the others go on serving. Threads rather than more
# workers because each worker is a whole copy of the application and its renderer, and the
# threads share one. Python runs one thread at a time, but a thread waiting on the network
# or sleeping lets the others run, and PDF renders that overlap take turns.
#
# The worker's main thread tells the arbiter it is alive every second whatever the threads
# are doing, so --timeout bounds a worker that has stopped answering altogether, not a
# request: a downstream that stops answering is reported by the view that called it, each
# call having a timeout of its own. Generous all the same, because restarting the worker
# kills every request in it, possibly between a network call and the row that records what
# became of it, which is the evidence an interrupted filing or delivery is resolved from.
#
# The longest request is a JPK_EWP submission, at three gateway calls of 60 seconds each
# around the packaging and the writes between them. Sending an invoice by mail is the next
# longest: a render of well under a second, followed by an SMTP conversation whose every
# step is given 30. --graceful-timeout is how long a deploy's SIGTERM waits for the requests
# in progress to finish, so it is above that, and whatever runs the image has to wait as long
# before it kills the process.
#
# The threads take memory from one pool. glibc gives each thread its own by default, and keeps in it
# what the thread took to read a file, so four threads would come to hold four times what one needs,
# though files are read one at a time (wad/turns.py).
export MALLOC_ARENA_MAX=1

# gunicorn.conf.py holds the access log.
exec gunicorn config.wsgi:application --config gunicorn.conf.py --bind [::]:8080 --threads 4 --timeout 300 --graceful-timeout 300
