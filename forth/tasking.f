\ ============================================================================
\ tasking.f -- true suspended-stack cooperative tasks
\
\ PAUSE saves and restores the VM data, return/tag, floating, locals, and active
\ exception stacks.  A task may therefore yield from nested calls while values
\ and locals remain live.  The dictionary and ordinary variables remain shared,
\ as expected for cooperative tasks.
\
\   ' worker task worker-task
\   worker-task activate
\   pause
\ ============================================================================

\ object header: xt | active | run-count | queued | initialized
variable task-ready-queue

: tasking-init  ( -- ior )
    task-ready-queue @ if 0 exit then
    queue-new dup if nip exit then
    drop task-ready-queue ! 0 ;

: (task-new)  { xt object -- object ior }
    (task-context-size) allocate dup if nip 0 swap exit then
    drop to object
    object (task-context-size) erase
    xt object !
    object 0 ;

: task-new  ( xt -- object ior )  0 (task-new) ;

: task  ( xt "name" -- )
    task-new throw create ,
    does> @ ;

: task-active?   ( task -- flag )  cell+ @ 0= 0= ;
: task-run-count ( task -- u )     2 cells + @ ;
: task-queued?   ( task -- flag )  3 cells + @ 0= 0= ;
: task-initialized? ( task -- flag )  4 cells + @ 0= 0= ;

defer (task-yield)

: (task-runner)  ( -- )
    current-task @ execute
    current-task
    false over cell+ !
    false swap 4 cells + !
    begin (task-yield) again ;

create task-start-thread
    ' (task-runner) ,

: activate  ( task -- )
    tasking-init throw
    dup task-active? if drop exit then
    dup task-initialized? 0= if
        dup task-start-thread (task-reset)
        true over 4 cells + !
    then
    true over cell+ !
    dup task-queued? 0= if
        true over 3 cells + !
        dup task-ready-queue @ queue-put throw
    then
    drop ;

: deactivate  ( task -- )  false swap cell+ ! ;
: task-stop   ( task -- )  deactivate ;

: (next-ready)  ( -- task|0 true | false )
    begin
        task-ready-queue @ queue-get
    while
        dup 0= if true exit then
        false over 3 cells + !
        dup task-active? if true exit then
        drop
    repeat
    false ;

: (switch-next)  { next -- }
    current-task dup if
        dup task-active? if
            true over 3 cells + !
            dup task-ready-queue @ queue-put throw
        then
        drop
    else
        task-ready-queue @ queue-put throw
    then
    next if 1 next 2 cells + +! then
    next (task-switch) ;

: pause  ( -- )
    tasking-init throw
    (next-ready) if (switch-next) then ;

' pause is (task-yield)

: stop  ( -- )
    current-task dup if
        deactivate pause
    else
        drop
    then ;

: task-steps  ( u -- )
    0 ?do pause loop ;

: task-free  ( task -- ior )
    dup task-active? over task-queued? or if drop -21 exit then
    free ;

: tasking-cleanup  ( -- ior )
    task-ready-queue @ dup 0= if drop 0 exit then
    dup queue-count if drop -21 exit then
    queue-free
    dup 0= if 0 task-ready-queue ! then ;
