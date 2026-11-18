\ ============================================================================
\ modules.f -- lightweight private/public namespaces over Search-Order
\
\ Usage:
\   module geometry
\     : internal-helper ... ;
\   export
\     : distance ... internal-helper ... ;
\   private
\     : another-helper ... ;
\   end-module
\
\   import geometry       \ public names enter the search order
\   ... distance ...
\   unimport
\
\ EXPORT and PRIVATE select the compilation section.  Exported definitions can
\ call private definitions, but IMPORT exposes only the public wordlist.
\ ============================================================================

16 constant module-max-depth
variable module-depth
create module-saved-current module-max-depth cells allot
create module-public-wids module-max-depth cells allot
create module-private-wids module-max-depth cells allot
create module-exported module-max-depth cells allot
variable module-new-public
variable module-new-private

: (module-slot)  ( table index -- addr )  cells + ;
: (module-vocabulary)  ( wid "name" -- )
    create ,
    does> @ >order ;

: module  ( "name" -- )
    module-depth @ dup module-max-depth >= if drop -53 throw then
    dup >r
    get-current module-saved-current r@ (module-slot) !
    0 module-exported r@ (module-slot) !

    wordlist dup module-new-public !
    module-public-wids r@ (module-slot) !
    wordlist dup module-new-private !
    module-private-wids r@ (module-slot) !

    module-new-public @ (module-vocabulary)
    module-new-private @ dup set-current >order
    1 module-depth +!
    r> drop
    ;

: export  ( -- )
    module-depth @ 0= if -22 throw then
    module-depth @ 1- dup >r
    module-exported r@ (module-slot) @ 0= if
        module-public-wids r@ (module-slot) @ >order
        true module-exported r@ (module-slot) !
    then
    module-public-wids r> (module-slot) @ set-current ;

: private  ( -- )
    module-depth @ 0= if -22 throw then
    module-depth @ 1-
    module-private-wids swap (module-slot) @ set-current ;

: end-module  ( -- )
    module-depth @ 0= if -22 throw then
    -1 module-depth +!
    module-depth @ dup >r
    module-saved-current r@ (module-slot) @ set-current
    module-exported r@ (module-slot) @ if previous then
    previous
    r> drop ;

: import    ( "module" -- )  ' execute ;
: unimport  ( -- )           previous ;
