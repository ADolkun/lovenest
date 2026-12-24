import { RuleTester } from 'eslint'
import { describe, it } from 'vitest'
import rule from '../../eslint-rules/button-has-name.js'

RuleTester.describe = describe
RuleTester.it = it

const unnamed = { errors: [{ messageId: 'unnamed' }] }

new RuleTester({ languageOptions: { parserOptions: { ecmaFeatures: { jsx: true } } } }).run('button-has-name', rule, {
  valid: [
    '<Button><Trash2 /> {t("delete")}</Button>',
    '<Button aria-label={t("delete")}><Trash2 /></Button>',
    '<button title={t("delete")}><Trash2 /></button>',
    '<Button><Trash2 /><span className="sr-only">{t("delete")}</span></Button>',
    '<Button>{busy ? <Loader2 /> : t("save")}</Button>',
    '<Button><img src="a.png" alt="Home" /></Button>',
    '<Button asChild><Link to="/">{t("home")}</Link></Button>',
    '<Button><Trans i18nKey="delete" /></Button>',
    '<Button {...props}><Trash2 /></Button>',
    '<button aria-hidden><span /></button>',
    '<Button><Plus /><span className="sr-only sm:not-sr-only">{t("add")}</span></Button>',
    '<Button><Plus /><span className="lg:hidden">{t("add")}</span></Button>',
    '<div><Trash2 /></div>',
  ],
  invalid: [
    { code: '<Button><Trash2 /></Button>', ...unnamed },
    { code: '<button><X size={10} /></button>', ...unnamed },
    { code: '<Button>{busy ? <Loader2 /> : <Send />}</Button>', ...unnamed },
    { code: '<Button>{busy && <Loader2 />}<Send /></Button>', ...unnamed },
    { code: '<Button><span aria-hidden>+</span></Button>', ...unnamed },
    { code: '<button><span className="dot" /></button>', ...unnamed },
    { code: '<Button><Plus /><span className="hidden sm:inline">{t("add")}</span></Button>', ...unnamed },
    { code: '<button aria-hidden={false}><X /></button>', ...unnamed },
    { code: '<button className="hidden sm:flex"><X /></button>', ...unnamed },
  ],
})
