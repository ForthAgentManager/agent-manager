\ ============================================================================
\ math_ext.f -- complex numbers and quaternions on the floating-point stack
\
\ Complex layout:    ( F: -- real imag )
\ Quaternion layout: ( F: -- w x y z )
\ ============================================================================

fvariable z-a-re
fvariable z-a-im
fvariable z-b-re
fvariable z-b-im

: (z-pop2)  ( F: ar ai br bi -- )
    z-b-im f! z-b-re f! z-a-im f! z-a-re f! ;

: zdup   ( F: r i -- r i r i )  fover fover ;
: zdrop  ( F: r i -- )          fdrop fdrop ;

: z+  ( F: a b -- a+b )
    (z-pop2)
    z-a-re f@ z-b-re f@ f+
    z-a-im f@ z-b-im f@ f+ ;

: z-  ( F: a b -- a-b )
    (z-pop2)
    z-a-re f@ z-b-re f@ f-
    z-a-im f@ z-b-im f@ f- ;

: z*  ( F: a b -- a*b )
    (z-pop2)
    z-a-re f@ z-b-re f@ f*
    z-a-im f@ z-b-im f@ f* f-
    z-a-re f@ z-b-im f@ f*
    z-a-im f@ z-b-re f@ f* f+ ;

: z/  ( F: a b -- a/b )
    (z-pop2)
    z-b-re f@ fdup f*
    z-b-im f@ fdup f* f+
    fdup f-near-epsilon f!
    z-a-re f@ z-b-re f@ f*
    z-a-im f@ z-b-im f@ f* f+
    f-near-epsilon f@ f/
    z-a-im f@ z-b-re f@ f*
    z-a-re f@ z-b-im f@ f* f-
    f-near-epsilon f@ f/ ;

: zconj  ( F: r i -- r -i )  fnegate ;
: zabs   ( F: r i -- magnitude )
    fdup f* fswap fdup f* f+ fsqrt ;
: zarg   ( F: r i -- angle )  fswap fatan2 ;

: zexp  ( F: r i -- exponential )
    z-a-im f! z-a-re f!
    z-a-re f@ fexp fdup
    z-a-im f@ fcos f*
    fswap z-a-im f@ fsin f* ;

: zln  ( F: r i -- logarithm )
    zdup zabs fln
    frot frot zarg ;

: zscale  ( F: r i scalar -- r' i' )
    fdup z-a-re f!
    f* fswap z-a-re f@ f* fswap ;

\ --- quaternions -------------------------------------------------------------
fvariable q-a-w
fvariable q-a-x
fvariable q-a-y
fvariable q-a-z
fvariable q-b-w
fvariable q-b-x
fvariable q-b-y
fvariable q-b-z

: (q-pop2)  ( F: aw ax ay az bw bx by bz -- )
    q-b-z f! q-b-y f! q-b-x f! q-b-w f!
    q-a-z f! q-a-y f! q-a-x f! q-a-w f! ;

: qdup  ( F: w x y z -- w x y z w x y z )
    q-a-z f! q-a-y f! q-a-x f! q-a-w f!
    q-a-w f@ q-a-x f@ q-a-y f@ q-a-z f@
    q-a-w f@ q-a-x f@ q-a-y f@ q-a-z f@ ;

: qdrop  ( F: w x y z -- )  fdrop fdrop fdrop fdrop ;

: q+  ( F: a b -- a+b )
    (q-pop2)
    q-a-w f@ q-b-w f@ f+
    q-a-x f@ q-b-x f@ f+
    q-a-y f@ q-b-y f@ f+
    q-a-z f@ q-b-z f@ f+ ;

: q-  ( F: a b -- a-b )
    (q-pop2)
    q-a-w f@ q-b-w f@ f-
    q-a-x f@ q-b-x f@ f-
    q-a-y f@ q-b-y f@ f-
    q-a-z f@ q-b-z f@ f- ;

: qconj  ( F: w x y z -- w -x -y -z )
    fnegate fswap fnegate fswap
    frot fnegate frot frot ;

: qnorm  ( F: w x y z -- magnitude )
    fdup f* fswap fdup f* f+
    fswap fdup f* f+
    fswap fdup f* f+ fsqrt ;

: q*  ( F: a b -- a*b )
    (q-pop2)
    \ w = aw*bw - ax*bx - ay*by - az*bz
    q-a-w f@ q-b-w f@ f*
    q-a-x f@ q-b-x f@ f* f-
    q-a-y f@ q-b-y f@ f* f-
    q-a-z f@ q-b-z f@ f* f-
    \ x = aw*bx + ax*bw + ay*bz - az*by
    q-a-w f@ q-b-x f@ f*
    q-a-x f@ q-b-w f@ f* f+
    q-a-y f@ q-b-z f@ f* f+
    q-a-z f@ q-b-y f@ f* f-
    \ y = aw*by - ax*bz + ay*bw + az*bx
    q-a-w f@ q-b-y f@ f*
    q-a-x f@ q-b-z f@ f* f-
    q-a-y f@ q-b-w f@ f* f+
    q-a-z f@ q-b-x f@ f* f+
    \ z = aw*bz + ax*by - ay*bx + az*bw
    q-a-w f@ q-b-z f@ f*
    q-a-x f@ q-b-y f@ f* f+
    q-a-y f@ q-b-x f@ f* f-
    q-a-z f@ q-b-w f@ f* f+ ;
